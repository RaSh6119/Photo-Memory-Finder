import os
import logging
import datetime
import google.auth
from google.auth import impersonated_credentials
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

# --- Explicit Service Account Email ---
SERVICE_ACCOUNT_EMAIL = "732072067872-compute@developer.gserviceaccount.com"

app = Flask(__name__)
logging.basicConfig(level=logging.INFO)

# --- CORS Helper Functions (ADDED) ---
def add_cors_headers(response):
    response.headers['Access-Control-Allow-Origin'] = '*'
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
    response.headers['Access-Control-Allow-Methods'] = 'POST, GET, OPTIONS'
    return response

app.after_request(add_cors_headers)
# -------------------------------------

# --- CREDENTIAL SETUP ---
# 1. Get the basic token credentials
source_credentials, project = google.auth.default()

# 2. Wrap them in Impersonated Credentials
signing_credentials = impersonated_credentials.Credentials(
    source_credentials=source_credentials,
    target_principal=SERVICE_ACCOUNT_EMAIL,
    target_scopes=["https://www.googleapis.com/auth/cloud-platform"],
    lifetime=3600
)

# 3. Initialize Clients
firestore_client = firestore.Client(project=PROJECT_ID, credentials=source_credentials)
storage_client = storage.Client(project=PROJECT_ID, credentials=signing_credentials)
vertexai.init(project=PROJECT_ID, location=LOCATION, credentials=source_credentials)

pc = Pinecone(api_key=PINECONE_API_KEY)
index = pc.Index(host=PINECONE_INDEX_HOST)

def generate_signed_url(blob_name):
    """Generates a V4 signed URL using the impersonated credentials."""
    try:
        bucket = storage_client.bucket(BUCKET_NAME)
        blob = bucket.blob(blob_name)
        
        # 'storage_client' uses signing_credentials, so explicit service account email 
        # is optional here, but good for clarity if needed.
        url = blob.generate_signed_url(
            version="v4",
            expiration=datetime.timedelta(minutes=15),
            method="GET",
        )
        return url
    except Exception as e:
        logging.error(f"Error signing URL: {e}")
        return f"Error signing URL: {str(e)}"

# CHANGED: Added OPTIONS method for CORS pre-flight
@app.route("/search", methods=["POST", "GET", "OPTIONS"])
def search():
    # CHANGED: Handle pre-flight OPTIONS request
    if request.method == "OPTIONS":
        return "", 204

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
        model = MultiModalEmbeddingModel.from_pretrained("multimodalembedding@001")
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