import os
import json
import logging
import base64
import mimetypes
from flask import Flask, request
from google.cloud import firestore, storage
import vertexai
from vertexai.generative_models import GenerativeModel, Part, HarmCategory, HarmBlockThreshold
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

# --- MODEL FALLBACK STRATEGY (Updated for 2025) ---
def get_working_gemini_model():
    """Tries to load the best available Gemini model based on your screenshot."""
    candidates = [
        "gemini-2.5-flash",      # Latest stable (June 2025)
        "gemini-2.0-flash-001",  # Previous stable (Feb 2025)
        "gemini-1.5-flash-002",  # Legacy fallback
        "gemini-1.5-flash"       # Generic legacy alias
    ]
    
    for model_name in candidates:
        try:
            # We just try to instantiate it; the real test is when we call it.
            # But usually, invalid names fail early or on first call.
            model = GenerativeModel(model_name)
            logging.info(f"Selected Gemini Model: {model_name}")
            return model, model_name
        except Exception:
            continue
    
    # Default fallback
    logging.warning("All model candidates failed locally. Defaulting to gemini-2.5-flash.")
    return GenerativeModel("gemini-2.5-flash"), "gemini-2.5-flash"

# Load the models globally
gemini_model, model_name_used = get_working_gemini_model()

# Note: The screenshot also showed 'multimodalembedding@001', 
# so 'multimodalembedding' generic alias should still work fine.
embed_model = MultiModalEmbeddingModel.from_pretrained("multimodalembedding")

# Ensure mimetypes are loaded
mimetypes.init()

# --- SAFETY SETTINGS ---
safety_settings = {
    HarmCategory.HARM_CATEGORY_HATE_SPEECH: HarmBlockThreshold.BLOCK_ONLY_HIGH,
    HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT: HarmBlockThreshold.BLOCK_ONLY_HIGH,
    HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT: HarmBlockThreshold.BLOCK_ONLY_HIGH,
    HarmCategory.HARM_CATEGORY_HARASSMENT: HarmBlockThreshold.BLOCK_ONLY_HIGH,
}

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
        # 1. Prepare Image for Gemini
        gcs_uri = f"gs://{bucket_name}/{gcs_path}"
        
        # Detect mime type
        mime_type, _ = mimetypes.guess_type(gcs_path)
        if not mime_type:
            mime_type = "image/jpeg" # Fallback
            
        logging.info(f"Detected MIME type: {mime_type} for {gcs_uri}")

        image_part = Part.from_uri(gcs_uri, mime_type=mime_type)

        # 2. Ask Gemini to Describe it
        prompt = "Describe this image in detail. Mention objects, colors, actions, text, and the mood. Be concise but thorough."
        
        try:
            # Pass safety_settings here to prevent blocks
            response = gemini_model.generate_content(
                [image_part, prompt],
                safety_settings=safety_settings
            )
            description = response.text
        except ValueError:
            logging.warning("Gemini response was blocked by safety filters. Using fallback.")
            description = "An image containing visual content."
        except Exception as gemini_err:
             logging.error(f"Gemini generation failed: {gemini_err}")
             description = f"Image processing error: {str(gemini_err)}"

        logging.info(f"Gemini Description: {description}")

        # 3. Embed the DESCRIPTION
        embeddings = embed_model.get_embeddings(contextual_text=description)
        vector = embeddings.text_embedding

        # 4. Upsert to Pinecone
        safe_metadata_desc = (description[:900] + '..') if len(description) > 900 else description
        
        index.upsert(
            vectors=[
                {
                    "id": image_id,
                    "values": vector,
                    "metadata": {
                        "gcs_path": gcs_path,
                        "ai_description": safe_metadata_desc
                    } 
                }
            ]
        )

        # 5. Update Firestore
        firestore_client.collection("images").document(image_id).update({
            "status": "indexed",
            "embedding_done": True,
            "ai_description": description,
            "model_used": model_name_used
        })
        
        logging.info(f"Successfully indexed {image_id}")
        return "", 204

    except Exception as e:
        # Log the full traceback to help debug
        logging.exception(f"Error in embed worker: {e}")
        return "Error", 500

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080)