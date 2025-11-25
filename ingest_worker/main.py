import base64
import json
import logging
import os
from datetime import datetime, timezone

from flask import Flask, request
from google.cloud import storage, firestore, pubsub_v1

# ---- Config from env ----
# Cloud Run sets GOOGLE_CLOUD_PROJECT; fall back to PROJECT_ID/GCP_PROJECT just in case.
PROJECT_ID = (
    os.environ.get("GOOGLE_CLOUD_PROJECT")
    or os.environ.get("PROJECT_ID")
    or os.environ.get("GCP_PROJECT")
)

PMF_BUCKET_NAME = os.environ.get("PMF_BUCKET_NAME", "pmf-photos")
PMF_EMBED_TOPIC = os.environ.get("PMF_EMBED_TOPIC", "pmf-embed-topic")

app = Flask(__name__)

# Explicitly tie all clients to the same project
storage_client = storage.Client(project=PROJECT_ID)
firestore_client = firestore.Client(project=PROJECT_ID)
publisher = pubsub_v1.PublisherClient()

# Allow either short topic name ("pmf-embed-topic") or full path
if PMF_EMBED_TOPIC.startswith("projects/"):
    embed_topic_path = PMF_EMBED_TOPIC
else:
    embed_topic_path = publisher.topic_path(PROJECT_ID, PMF_EMBED_TOPIC)


@app.route("/", methods=["POST"])
def handle_pubsub_push():
    """
    Handles a classic Pub/Sub push (NO CloudEvents, NO payload unwrapping).

    Expects envelope:
      { "message": { "data": "<base64 json>", "attributes": {...} }, ... }

    Where decoded data is:
      {
        "imageId": "...",
        "bucket": "pmf-photos",
        "gcsPath": "uploads/<user>/<id>.txt",
        "userId": "...",
        "originalFilename": "..."
      }
    """
    envelope = request.get_json(silent=True)
    logging.info("📩 Received envelope: %s", envelope)

    if not envelope or "message" not in envelope:
        logging.error("Bad Pub/Sub push: no message field.")
        return ("Bad Request: missing message", 400)

    msg = envelope["message"]

    try:
        payload = msg.get("data", "")
        decoded = base64.b64decode(payload).decode("utf-8")
        data = json.loads(decoded)
        logging.info("Decoded data: %s", data)
    except Exception as e:
        logging.exception("Failed to decode Pub/Sub message: %s", e)
        return ("Bad Request: decode error", 400)

    image_id = data["imageId"]
    bucket_name = data.get("bucket", PMF_BUCKET_NAME)
    gcs_path = data["gcsPath"]

    # 1) Download from GCS (sanity check + fake EXIF)
    bucket = storage_client.bucket(bucket_name)
    blob = bucket.blob(gcs_path)

    try:
        image_bytes = blob.download_as_bytes()
    except Exception as e:
        logging.exception("Could not download blob %s/%s: %s",
                          bucket_name, gcs_path, e)
        # Mark error but still ack so it doesn’t hammer retries
        firestore_client.collection("images").document(image_id).update({
            "status": "ingest-error",
            "ingestError": str(e),
            "ingestedAt": datetime.now(timezone.utc),
        })
        return ("", 204)

    # 2) Fake EXIF / metadata for now
    exif = {"size_bytes": len(image_bytes)}

    # 3) Update Firestore doc
    doc_ref = firestore_client.collection("images").document(image_id)
    doc_ref.update({
        "status": "ingested",
        "exif": exif,
        "ingestedAt": datetime.now(timezone.utc),
    })
    logging.info("✅ Firestore updated for image %s", image_id)

    # 4) Publish message to embed topic for the next stage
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

    # Pub/Sub just needs any 2xx to treat as success
    return ("", 204)


@app.route("/", methods=["GET"])
def health():
    return "ingest-worker ok", 200