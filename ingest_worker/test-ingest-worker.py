import base64
import json
import logging
import os
from datetime import datetime, timezone

from flask import Flask, request
from google.cloud import storage, firestore, pubsub_v1

logging.basicConfig(level=logging.INFO)

# --------------------------------------------------
# LOAD CONFIGURATION FROM ENVIRONMENT
# --------------------------------------------------

# GCP Project ID (Cloud Run or local env)
PROJECT_ID = os.environ.get("GCP_PROJECT") or os.environ["PROJECT_ID"]

# Default Cloud Storage bucket for images
PMF_BUCKET_NAME = os.environ.get("PMF_BUCKET_NAME", "pmf-photos")

# Pub/Sub topic where embed jobs are published
PMF_EMBED_TOPIC = os.environ.get("PMF_EMBED_TOPIC", "pmf-embed-topic")

app = Flask(__name__)

# --------------------------------------------------
# INITIALIZE CLOUD CLIENTS
# --------------------------------------------------

storage_client = storage.Client()
firestore_client = firestore.Client()
publisher = pubsub_v1.PublisherClient()

# Fully qualified Pub/Sub topic path
embed_topic_path = publisher.topic_path(PROJECT_ID, PMF_EMBED_TOPIC)

# --------------------------------------------------
# MAIN INGEST ENDPOINT — RECEIVES PUB/SUB PUSH
# --------------------------------------------------

@app.route("/", methods=["POST"])
def handle_pubsub_push():
    """
    Handles a classic Pub/Sub push message.

    Expected format:
    {
        "message": {
            "data": "base64-encoded JSON"
        }
    }

    This worker:
    1. Decodes the Pub/Sub message.
    2. Downloads the image from Cloud Storage.
    3. Stores EXIF/basic metadata in Firestore.
    4. Publishes a new message to the embed-worker topic.
    """
    envelope = request.get_json(silent=True)
    logging.info("Received envelope: %s", envelope)

    # Validate Pub/Sub envelope
    if not envelope or "message" not in envelope:
        logging.error("Bad Pub/Sub push: no message field.")
        return ("Bad Request: missing message", 400)

    msg = envelope["message"]

    # --------------------------------------------
    # Decode base64 payload into JSON
    # --------------------------------------------

    try:
        payload = msg.get("data", "")
        decoded = base64.b64decode(payload).decode("utf-8")
        data = json.loads(decoded)
        logging.info("Decoded data: %s", data)
    except Exception as e:
        logging.exception("Failed to decode pubsub message: %s", e)
        return ("Bad Request: decode error", 400)

    # Extract required fields for ingest
    image_id = data["imageId"]
    bucket_name = data.get("bucket", PMF_BUCKET_NAME)
    gcs_path = data["gcsPath"]

    bucket = storage_client.bucket(bucket_name)
    blob = bucket.blob(gcs_path)

    # --------------------------------------------
    # Download the image from Cloud Storage
    # --------------------------------------------

    try:
        image_bytes = blob.download_as_bytes()
    except Exception as e:
        # If download fails → mark Firestore doc as ingest-error
        logging.exception("Could not download blob %s/%s: %s",
                          bucket_name, gcs_path, e)
        firestore_client.collection("images").document(image_id).update({
            "status": "ingest-error",
            "ingestError": str(e),
            "ingestedAt": datetime.now(timezone.utc),
        })
        return ("", 204)

    # Basic "EXIF-like" metadata (size only for now)
    exif = {"size_bytes": len(image_bytes)}


    # --------------------------------------------
    # Update Firestore to mark ingestion success
    # --------------------------------------------
    doc_ref = firestore_client.collection("images").document(image_id)
    doc_ref.update({
        "status": "ingested",
        "exif": exif,
        "ingestedAt": datetime.now(timezone.utc),
    })

    # --------------------------------------------
    # Publish message to the embed-worker
    # --------------------------------------------
    embed_msg = {
        "imageId": image_id,
        "bucket": bucket_name,
        "gcsPath": gcs_path,
        "userId": data.get("userId"),
        "originalFilename": data.get("originalFilename"),
    }
    publisher.publish(
        embed_topic_path,
        json.dumps(embed_msg).encode("utf-8"),
    )

    logging.info("Ingest complete for %s; published to %s",
                 image_id, embed_topic_path)
    return ("", 204)

# --------------------------------------------------
# SIMPLE HEALTH CHECK
# --------------------------------------------------

@app.get("/")
def health():
    return "ingest-worker ok"
