import os
import logging
import datetime
from flask import Flask, request, jsonify
from google.cloud import firestore, storage
import vertexai
from vertexai.vision_models import MultiModalEmbeddingModel
from pinecone import Pinecone

# Config
PROJECT_ID = os.environ.get("GCP_PROJECT") or "photomemoryfinder"
LOCATION = "us-central1"
BUCKET_NAME = os.environ.get("PMF_BUCKET_NAME", "pmf-photos")
PINECONE_API_KEY = os.environ.get("PINECONE_API_KEY")
PINECONE_INDEX_HOST = os.environ.get("PINECONE_INDEX_HOST")

app = Flask(__name__)
logging.basicConfig(level=logging.INFO)

# Initialize Clients
firestore_client = firestore.Client()
storage_client = storage.Client()
vertexai.init(project=PROJECT_ID, location=LOCATION)
pc = Pinecone(api_key=PINECONE_API_KEY)
index = pc.Index(host=PINECONE_INDEX_HOST)

def generate_signed_url(blob_name):
    """Generates a V4 signed URL which is valid for 15 minutes."""
    try:
        bucket = storage_client.bucket(BUCKET_NAME)
        blob = bucket.blob(blob_name)
        url = blob.generate_signed_url(
            version="v4",
            expiration=datetime.timedelta(minutes=15),
            method="GET",
        )
        return url
    except Exception as e:
        logging.error(f"Error signing URL: {e}")
        return None

@app.route("/search", methods=["POST", "GET"])
def search():
    # 1. Get the query text
    query_text = request.args.get("q")
    if request.method == "POST":
        data = request.get_json(silent=True)
        if data:
            query_text = data.get("query")
    
    if not query_text:
        return jsonify({"error": "Missing query"}), 400

    logging.info(f"Searching for: {query_text}")

    try:
        # 2. Convert text to vector using Vertex AI
        model = MultiModalEmbeddingModel.from_pretrained("multimodalembedding")
        embeddings = model.get_embeddings(contextual_text=query_text)
        vector = embeddings.text_embedding

        # 3. Query Pinecone (Vector Search)
        search_results = index.query(
            vector=vector,
            top_k=10,
            include_metadata=True
        )

        results = []
        for match in search_results["matches"]:
            image_id = match["id"]
            score = match["score"]
            
            # Get GCS path from Pinecone metadata (fastest) 
            # or fetch from Firestore if you need more details
            gcs_path = match["metadata"].get("gcs_path")
            
            if gcs_path:
                signed_url = generate_signed_url(gcs_path)
                results.append({
                    "imageId": image_id,
                    "score": score,
                    "url": signed_url,
                    "filename": os.path.basename(gcs_path)
                })

        return jsonify({"results": results})

    except Exception as e:
        logging.exception(f"Search failed: {e}")
        return jsonify({"error": str(e)}), 500

@app.route("/", methods=["GET"])
def health():
    return "Search API is running"

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080)
