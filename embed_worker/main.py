import os
import json
import logging
import base64
import mimetypes  # <--- Added to detect PNG vs JPG
from flask import Flask, request
from google.cloud import firestore, storage
import vertexai
from vertexai.generative_models import GenerativeModel, Part
from vertexai.vision_models import MultiModalEmbeddingModel
from pinecone import Pinecone

# Config
PROJECT_ID = os.environ.get("GCP_PROJECT") or "photomemoryfinder"
LOCATION = "us-central1"
PINECONE_API_KEY = os.environ.get("PINECONE_API_KEY")
PINECONE_INDEX_HOST = os.environ.get("PINECONE_INDEX_HOST")

app = Flask(__name__)
logging.basicConfig(level=logging.INFO)

# Initialize Clients
firestore_client = firestore.Client()
vertexai.init(project=PROJECT_ID, location=LOCATION)
pc = Pinecone(api_key=PINECONE_API_KEY)
index = pc.Index(host=PINECONE_INDEX_HOST)

# --- LOAD MODELS ---
gemini_model = GenerativeModel("gemini-1.5-flash-001")
embed_model = MultiModalEmbeddingModel.from_pretrained("multimodalembedding")

@app.route("/", methods=["POST"])
def handle_embed():
    envelope = request.get_json(silent=True)
    if not envelope:
        return "No JSON", 400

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

    logging.info(f"Processing image: {image_id}")

    try:
        # 1. Prepare Image for Gemini (With correct MIME type)
        gcs_uri = f"gs://{bucket_name}/{gcs_path}"
        
        # Detect mime type (e.g., 'image/png' or 'image/jpeg')
        mime_type, _ = mimetypes.guess_type(gcs_path)
        if not mime_type:
            mime_type = "image/jpeg" # Fallback
            
        logging.info(f"Detected MIME type: {mime_type} for {gcs_uri}")

        image_part = Part.from_uri(gcs_uri, mime_type=mime_type)

        # 2. Ask Gemini to Describe it
        prompt = "Describe this image in detail. Mention objects, colors, actions, text, and the mood. Be concise but thorough."
        response = gemini_model.generate_content([image_part, prompt])
        description = response.text
        logging.info(f"Gemini Description: {description}")

        # 3. Embed the DESCRIPTION
        embeddings = embed_model.get_embeddings(contextual_text=description)
        vector = embeddings.text_embedding

        # 4. Upsert to Pinecone
        index.upsert(
            vectors=[
                {
                    "id": image_id,
                    "values": vector,
                    "metadata": {
                        "gcs_path": gcs_path,
                        "ai_description": description
                    } 
                }
            ]
        )

        # 5. Update Firestore
        firestore_client.collection("images").document(image_id).update({
            "status": "indexed",
            "embedding_done": True,
            "ai_description": description,
            "model_used": "gemini-1.5-flash"
        })
        
        logging.info(f"Successfully indexed {image_id}")
        return "", 204

    except Exception as e:
        logging.exception(f"Error in embed worker: {e}")
        return "Error", 500

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080)