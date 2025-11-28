import os
import logging
import datetime
import json
import google.auth
from google.auth import impersonated_credentials
from flask import Flask, request, jsonify
from google.cloud import firestore, storage
import vertexai
from vertexai.generative_models import GenerativeModel, GenerationConfig
from vertexai.vision_models import MultiModalEmbeddingModel
from pinecone import Pinecone

# Config
PROJECT_ID = os.environ.get("GCP_PROJECT") or "photomemoryfinder"
LOCATION = "us-central1"
BUCKET_NAME = os.environ.get("PMF_BUCKET_NAME", "pmf-photos")
PINECONE_API_KEY = os.environ.get("PINECONE_API_KEY")
PINECONE_INDEX_HOST = os.environ.get("PINECONE_INDEX_HOST")
SERVICE_ACCOUNT_EMAIL = "732072067872-compute@developer.gserviceaccount.com"

app = Flask(__name__)
logging.basicConfig(level=logging.INFO)

# --- CORS Helper ---
def add_cors_headers(response):
    response.headers['Access-Control-Allow-Origin'] = '*'
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
    response.headers['Access-Control-Allow-Methods'] = 'POST, GET, OPTIONS'
    return response

app.after_request(add_cors_headers)

# --- CREDENTIALS ---
source_credentials, project = google.auth.default()
signing_credentials = impersonated_credentials.Credentials(
    source_credentials=source_credentials,
    target_principal=SERVICE_ACCOUNT_EMAIL,
    target_scopes=["https://www.googleapis.com/auth/cloud-platform"],
    lifetime=3600
)

# --- CLIENTS ---
firestore_client = firestore.Client(project=PROJECT_ID, credentials=source_credentials)
storage_client = storage.Client(project=PROJECT_ID, credentials=signing_credentials)
vertexai.init(project=PROJECT_ID, location=LOCATION, credentials=source_credentials)

pc = Pinecone(api_key=PINECONE_API_KEY)
index = pc.Index(host=PINECONE_INDEX_HOST)

# --- LOAD MODELS ---
# Judge/Reranker Model (Must match what works in your region)
ranking_model = GenerativeModel("gemini-2.5-flash")

# Embedding Model (Must match the worker's version)
embed_model = MultiModalEmbeddingModel.from_pretrained("multimodalembedding@001")


def generate_signed_url(blob_name):
    """Generates a V4 signed URL."""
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

def rerank_results(query, initial_matches):
    """Uses Gemini to filter and resort the vector search results with weighted logic."""
    if not initial_matches:
        return []

    # 1. Prepare the prompt for Gemini
    candidates_text = ""
    valid_candidates = {} 
    
    for i, match in enumerate(initial_matches):
        img_id = match['id']
        desc = match['metadata'].get('ai_description', 'No description')
        candidates_text += f"ID: {img_id}\nDescription: {desc}\n\n"
        valid_candidates[img_id] = match 

    # --- WEIGHTED PROMPT ---
    prompt = f"""
    You are an intelligent search ranking system.
    
    User Query: "{query}"
    
    Here is a list of candidate images with their descriptions:
    
    {candidates_text}
    
    Task:
    1. Select images relevant to the query.
    2. Rank them based on the PROMINENCE of the queried object.
       - HIGH WEIGHT: The object is the main subject, large, or in the foreground.
       - MEDIUM WEIGHT: The object is present but shares focus with other elements.
       - LOW WEIGHT: The object is small, in the background, or just a minor detail.
    3. Return a JSON object with a list of "ids" sorted from Highest Weight to Lowest Weight.
    
    Example Output:
    {{
        "ids": ["id_best_match", "id_good_match", "id_okay_match"]
    }}
    """

    try:
        # 2. Call Gemini
        response = ranking_model.generate_content(
            prompt,
            generation_config=GenerationConfig(response_mime_type="application/json")
        )
        
        # 3. Parse JSON
        ranked_data = json.loads(response.text)
        ranked_ids = ranked_data.get("ids", [])
        
        logging.info(f"Reranking: kept {len(ranked_ids)} of {len(initial_matches)} results")

        # 4. Reconstruct the results list
        final_results = []
        for img_id in ranked_ids:
            if img_id in valid_candidates:
                final_results.append(valid_candidates[img_id])
                
        return final_results

    except Exception as e:
        logging.error(f"Reranking failed: {e}")
        return initial_matches


@app.route("/search", methods=["POST", "GET", "OPTIONS"])
def search():
    if request.method == "OPTIONS":
        return "", 204

    query_text = request.args.get("q")
    if request.method == "POST":
        data = request.get_json(silent=True)
        if data:
            query_text = data.get("query")
    
    if not query_text:
        return jsonify({"error": "Missing query"}), 400

    logging.info(f"Searching for: {query_text}")

    try:
        # 1. Embed Query
        embeddings = embed_model.get_embeddings(contextual_text=query_text)
        vector = embeddings.text_embedding

        # 2. Vector Search (Get Top 20 Candidates)
        search_results = index.query(
            vector=vector,
            top_k=20, 
            include_metadata=True
        )
        
        matches = search_results["matches"]

        # 3. AI Reranking
        if matches:
            matches = rerank_results(query_text, matches)

        # 4. Format Results
        results = []
        for match in matches:
            image_id = match["id"]
            score = match.get("score", 0)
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