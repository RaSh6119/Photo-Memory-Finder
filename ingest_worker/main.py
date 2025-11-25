import ast
import base64
import os
from datetime import datetime, timezone
from io import BytesIO

from flask import Flask, request, jsonify
from google.cloud import storage, firestore, pubsub_v1
from google.api_core.exceptions import NotFound
from PIL import Image, ExifTags

# -------------------------------------------------------------------
# App + clients
# -------------------------------------------------------------------

app = Flask(__name__)

PROJECT_ID = os.environ.get("GOOGLE_CLOUD_PROJECT")
EMBED_TOPIC = os.environ.get("PMF_EMBED_TOPIC", "pmf-embed-topic")

storage_client = storage.Client()
firestore_client = firestore.Client()
pubsub_client = pubsub_v1.PublisherClient()
embed_topic_path = pubsub_client.topic_path(PROJECT_ID, EMBED_TOPIC)


# -------------------------------------------------------------------
# Helpers
# -------------------------------------------------------------------

def _extract_pubsub_message(envelope: dict):
    """
    Supports both:
      1) Custom Pub/Sub push:
         { "message": { "data": "..." } }

      2) Eventarc CloudEvent JSON:
         { "data": { "message": { "data": "..." } } }
    """
    if not envelope:
        return None

    # Custom Pub/Sub mode (what Eventarc is using for you)
    if isinstance(envelope.get("message"), dict):
        return envelope["message"]

    # Eventarc CloudEvent style
    data = envelope.get("data")
    if isinstance(data, dict) and isinstance(data.get("message"), dict):
        return data["message"]

    return None


def _decode_payload(message: dict):
    """Decode the original dict that upload-api published as str(dict)."""
    raw = message.get("data")
    if raw is None:
        raise ValueError("No 'data' field in Pub/Sub message")

    # raw is base64-encoded bytes
    payload_str = base64.b64decode(raw).decode("utf-8")

    # upload-api used str(dict) not JSON, so use literal_eval
    # (safe subset of eval)
    return ast.literal_eval(payload_str)


# -------------------------------------------------------------------
# Main handler
# -------------------------------------------------------------------

@app.post("/")
def handle_pubsub():
    envelope = request.get_json(silent=True)
    if envelope is None:
        print("No JSON in request body")
        return ("Bad Request: no JSON", 400)

    message = _extract_pubsub_message(envelope)
    if not message:
        print("Unexpected Pub/Sub envelope:", envelope)
        # 200 so the bad message doesn't get retried forever
        return ("Bad Request: bad envelope", 200)

    # ---- Decode payload from upload-api ----
    try:
        payload = _decode_payload(message)
    except Exception as e:
        print("Failed to decode payload:", e, "raw:", message.get("data"))
        return ("Bad Request: decode error", 200)

    print("Decoded payload:", payload)

    image_id = payload.get("imageId")
    bucket_name = payload.get("bucket")
    gcs_path = payload.get("gcsPath")

    if not (image_id and bucket_name and gcs_path):
        print("Missing required fields in payload:", payload)
        return ("Bad Request: missing fields", 200)

    # ---- Download file from GCS (with NotFound handling) ----
    bucket = storage_client.bucket(bucket_name)
    blob = bucket.blob(gcs_path)

    try:
        image_bytes = blob.download_as_bytes()
    except NotFound:
        print(f"GCS object not found: gs://{bucket_name}/{gcs_path} "
              f"for image_id={image_id}")
        # Ack message so Pub/Sub stops retrying this bad entry
        return jsonify({"status": "missing-gcs-object"}), 200
    except Exception as e:
        print("Unexpected error downloading from GCS:", e)
        return ("Internal error downloading object", 500)

    # ---- EXIF extraction (safe for non-image files) ----
    exif_data = {}
    try:
        image = Image.open(BytesIO(image_bytes))
        exif_raw = image._getexif()
        if exif_raw:
            for tag, val in exif_raw.items():
                name = ExifTags.TAGS.get(tag, tag)
                exif_data[name] = val
    except Exception as e:
        # For txt / non-image content this is expected
        print("EXIF extraction failed:", e)

    # ---- Firestore update ----
    try:
        firestore_client.collection("images").document(image_id).update(
            {
                "exif": exif_data,
                "status": "ingested",
                "ingestedAt": datetime.now(timezone.utc),
            }
        )
    except Exception as e:
        print("Failed to update Firestore for image_id", image_id, ":", e)
        # Still continue to try publishing embed message
        # but report 500 so you notice in logs
        return ("Internal error updating Firestore", 500)

    # ---- Publish to embed-topic (non-fatal if it fails) ----
    try:
        pubsub_client.publish(
            embed_topic_path,
            data=str(payload).encode("utf-8"),
        )
    except Exception as e:
        print("Failed to publish to embed topic:", e)
        # Do NOT fail ingestion just because embed step failed

    return jsonify({"status": "ok"}), 200


# -------------------------------------------------------------------
# Entry point for local testing (optional)
# -------------------------------------------------------------------

if __name__ == "__main__":
    # For local testing only; Cloud Run will use gunicorn
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")), debug=True)
