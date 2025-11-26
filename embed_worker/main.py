import os
import json
import logging
import base64
from flask import Flask, request
from google.cloud import firestore, storage
import vertexai
from vertexai.vision_models import MultiModalEmbeddingModel, Image
from pinecone import Pinecone

# Config
PROJECT_ID = os.environ.get("GCP_PROJECT") or "photomemoryfinder"
LOCATION = "us-central1"
PINECONE_API_KEY = os.environ.get("PINECONE_API_KEY")
PINECONE_INDEX_HOST = os.environ.get("PINECONE_INDEX_HOST") # e.g., [https://pmf-index-xyz.svc.pinecone.io](https://pmf-index-xyz.svc.pinecone.io)

app = Flask(__name__)
logging.basicConfig(level=logging.INFO)

# Initialize Clients
firestore_client = firestore.Client()
vertexai.init(project=PROJECT_ID, location=LOCATION)
pc = Pinecone(api_key=PINECONE_API_KEY)
index = pc.Index(host=PINECONE_INDEX_HOST)

@app.route("/", methods=["POST"])
def handle_embed():
    envelope = request.get_json(silent=True)
    if not envelope:
        return "No JSON", 400

    # 1. Decode Pub/Sub Message
    if "message" not in envelope:
        return "Invalid Envelope", 400
    
    try:
        msg_data = json.loads(base64.b64decode(envelope["message"]["data"]).decode("utf-8"))
    except Exception as e:
        logging.error(f"Failed to decode message: {e}")
        return "Invalid Message", 400

    image_id = msg_data.get("imageId")
    gcs_path = msg_data.get("gcsPath")
    bucket_name = msg_data.get("bucket")

    logging.info(f"Embedding image: {image_id}")

    try:
        # 2. Generate Embedding using Vertex AI
        model = MultiModalEmbeddingModel.from_pretrained("multimodalembedding")
        
        # We can pass the GCS URI directly if it's in the same project!
        gcs_uri = f"gs://{bucket_name}/{gcs_path}"
        image = Image.load_from_file(gcs_uri)
        
        embeddings = model.get_embeddings(image=image)
        vector = embeddings.image_embedding  # This is a list of 1408 floats

        # 3. Upsert to Vector DB (Pinecone)
        # We store the imageId as the ID, and the vector as the values
        index.upsert(
            vectors=[
                {
                    "id": image_id,
                    "values": vector,
                    "metadata": {"gcs_path": gcs_path} # Optional metadata
                }
            ]
        )

        # 4. Update Firestore
        firestore_client.collection("images").document(image_id).update({
            "status": "indexed",
            "embedding_done": True
        })
        
        logging.info(f"Successfully indexed {image_id}")
        return "", 204

    except Exception as e:
        logging.exception(f"Error in embed worker: {e}")
        return "Error", 500

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080)
