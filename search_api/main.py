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

# --- CREDENTIAL SETUP (The Fix for "Missing Private Key") ---
# 1. Get the basic token credentials (which lack signing capability)
source_credentials, project = google.auth.default()

# 2. Wrap them in Impersonated Credentials (which enables API-based signing)
signing_credentials = impersonated_credentials.Credentials(
    source_credentials=source_credentials,
    target_principal=SERVICE_ACCOUNT_EMAIL,
    target_scopes=["[https://www.googleapis.com/auth/cloud-platform](https://www.googleapis.com/auth/cloud-platform)"],
    lifetime=3600
)

# 3. Initialize Clients with these "smart" credentials
# Note: Firestore and Vertex AI can use the default source_credentials, 
# but Storage NEEDS the signing_credentials to generate signed URLs.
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
        
        # Now we don't need to pass service_account_email explicitly here
        # because 'storage_client' is already initialized with the signing capability.
        url = blob.generate_signed_url(
            version="v4",
            expiration=datetime.timedelta(minutes=15),
            method="GET",
        )
        return url
    except Exception as e:
        logging.error(f"Error signing URL: {e}")
        return f"Error signing URL: {str(e)}"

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