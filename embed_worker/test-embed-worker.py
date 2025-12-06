import os
import json
import logging
import base64
import mimetypes
from flask import Flask, request
from google.cloud import firestore, storage
import vertexai
from vertexai.generative_models import GenerativeModel, Part, HarmCategory, HarmBlockThreshold
from vertexai.vision_models import MultiModalEmbeddingModel, Image
from pinecone import Pinecone

# -------------------------------
# CONFIGURATION
# -------------------------------

# Load environment variables for GCP and Pinecone
PROJECT_ID = os.environ.get("GCP_PROJECT") or "photomemoryfinder"
LOCATION = "us-central1"
PINECONE_API_KEY = os.environ.get("PINECONE_API_KEY")
PINECONE_INDEX_HOST = os.environ.get("PINECONE_INDEX_HOST")

app = Flask(__name__)
logging.basicConfig(level=logging.INFO)

# -------------------------------
# INITIALIZE CLIENTS (Firestore, VertexAI, Pinecone)
# -------------------------------
firestore_client = firestore.Client()

# Initialize Vertex AI environment
vertexai.init(project=PROJECT_ID, location=LOCATION)

# Initialize Pinecone
pc = Pinecone(api_key=PINECONE_API_KEY)
index = pc.Index(host=PINECONE_INDEX_HOST)

# -------------------------------
# LOAD AI MODELS
# -------------------------------

# Gemini model for generating image descriptions
gemini_model = GenerativeModel("gemini-2.5-flash")

# Multimodal embedding model (image + text)
embed_model = MultiModalEmbeddingModel.from_pretrained("multimodalembedding@001")

# Ensure MIME type database is loaded
mimetypes.init()

# -------------------------------
# SAFETY SETTINGS FOR GEMINI OUTPUT
# -------------------------------

safety_settings = {
    HarmCategory.HARM_CATEGORY_HATE_SPEECH: HarmBlockThreshold.BLOCK_ONLY_HIGH,
    HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT: HarmBlockThreshold.BLOCK_ONLY_HIGH,
    HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT: HarmBlockThreshold.BLOCK_ONLY_HIGH,
    HarmCategory.HARM_CATEGORY_HARASSMENT: HarmBlockThreshold.BLOCK_ONLY_HIGH,
}

# -------------------------------
# MAIN ENDPOINT — PROCESSES PUB/SUB MESSAGES
# -------------------------------

@app.route("/", methods=["POST"])

def handle_embed():
    # Parse JSON Pub/Sub envelope
    envelope = request.get_json(silent=True)
    if not envelope:
        return "No JSON", 400

    if "message" not in envelope:
        return "Invalid Envelope", 400
    
    # Decode Pub/Sub message (base64 → JSON)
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
        # -------------------------------
        # 1. Prepare image for Gemini model
        # -------------------------------

        # Build Cloud Storage URI
        gcs_uri = f"gs://{bucket_name}/{gcs_path}"
        
        # Auto-detect MIME type
        mime_type, _ = mimetypes.guess_type(gcs_path)
        if not mime_type:
            mime_type = "image/jpeg" # Fallback
            
        logging.info(f"Detected MIME type: {mime_type} for {gcs_uri}")

         # Create a Gemini-ready "Part" object representing the image
        image_part = Part.from_uri(gcs_uri, mime_type=mime_type)

         # -------------------------------
        # 2. Ask Gemini to describe the image
        # -------------------------------

        prompt = "Describe this image in detail. Mention objects, colors, actions, text, and the mood. Be concise but thorough."
        
        try:
            # Input is: [image, text prompt]
            response = gemini_model.generate_content(
                [image_part, prompt],
                safety_settings=safety_settings
            )
            description = response.text

        except ValueError:
            # Triggered when AI output was blocked by safety filters
            logging.warning("Gemini response was blocked by safety filters. Using fallback.")
            description = "An image containing visual content."
        except Exception as gemini_err:
             logging.error(f"Gemini generation failed: {gemini_err}")
             description = f"Image processing error: {str(gemini_err)}"

        logging.info(f"Gemini Description: {description}")

        # -------------------------------
        # 3. Generate MULTIMODAL embeddings (image + AI text)
        # -------------------------------

        # Load image into Vertex AI Image format
        vertex_image = Image.load_from_file(gcs_uri)
        
        # Limit text for embedding model safety
        safe_description_for_embedding = description[:1000]
        
        try:
            # KEY: Include both image + textual context → richer embedding
            embeddings = embed_model.get_embeddings(
                image=vertex_image,
                contextual_text=safe_description_for_embedding
            )
            # Extract vector (float array)
            vector = embeddings.image_embedding # Use the combined image embedding
        except Exception as embed_err:
            logging.error(f"Embedding generation failed: {embed_err}")
            raise embed_err 

        # -------------------------------
        # 4. Upsert vector + metadata into Pinecone
        # -------------------------------

        # Truncate description for metadata limits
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

        # -------------------------------
        # 5. Update Firestore document
        # -------------------------------

        firestore_client.collection("images").document(image_id).update({
            "status": "indexed",
            "embedding_done": True,
            "ai_description": description,
            "model_used": "gemini-2.5-flash + hybrid-embed"
        })
        
        logging.info(f"Successfully indexed {image_id}")
        return "", 204

    except Exception as e:
        logging.exception(f"Error in embed worker: {e}")
        return "Error", 500

# -------------------------------
# LOCAL DEV ENTRYPOINT
# -------------------------------
if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080)