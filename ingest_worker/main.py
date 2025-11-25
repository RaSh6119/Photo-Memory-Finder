import ast
import base64
import os
from datetime import datetime, timezone
from io import BytesIO

from flask import Flask, request, jsonify
from google.cloud import storage, firestore, pubsub_v1
from google.api_core.exceptions import NotFound
from PIL import Image, ExifTags

app = Flask(__name__)

# -------------------------------------------------------------------
# Config + clients
# -------------------------------------------------------------------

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

      2) Eventarc CloudEvent-like JSON:
         { "data": { "message": { "data": "..." } } }
    """
    if not envelope:
        return None

    # Direct Pub/Sub push format
    msg = envelope.get("message")
    if isinstance(msg, dict):
        return msg

    # Eventarc style: { "data": { "message": { ... } } }
    data = envelope.get("data")
    if isinstance(data, dict):
        msg2 = data.get("message")
        if isinstance(msg2, dict):
            return msg2

    return None


def _decode_payload(message: dict):
    """Decode the original dict published by upload-api as str(dict)."""
    raw = message.get("data")
    if raw is None:
        raise ValueError("No 'data' field in Pub/Sub message")

    payload_str = base64.b64decode(raw).decode("utf-8")
    # upload-api used str(dict), not JSON
    return ast.literal_eval(payload_str)


# -------------------------------------------------------------------
# Main handler
# -------------------------------------------------------------------

@app.post("/")
def handle_pubsub_push():
    # Parse incoming JSON
    envelope = request.get_json(silent=True)
    if envelope is None:
        print("No JSON in request body")
        return ("Bad Request: no JSON", 400)

    message = _extract_pubsub_message(envelope)
    if not message:
        print("Unexpected Pub/Sub envelope:", envelope)
        # 200 so bad test messages don't retry forever
        return ("Bad Request: bad envelope", 200)

    # ---- Decode payload from upload-api ----
    try:
        payload = _decode_payload(message)
    except Exception as e:
        print("Failed to decode payload:", e, "raw:", message.get("data"))
        # Ack so broken messages don't retry
        return ("Bad Request: decode error", 200)

    print("Decoded payload:", payload)

    image_id = payload.get("imageId")
    bucket_name = payload.get("bucket")
    gcs_path = payload.get("gcsPath")

    if not (image_id and bucket_name and gcs_path):
        print("Missing required fields in payload:", payload)
        return ("Bad Request: missing fields", 200)

    bucket = storage_client.bucket(bucket_name)
    blob = bucket.blob(gcs_path)

    # ---- Make sure the object actually exists ----
    try:
        if not blob.exists():
            print(f"GCS object does not exist: gs://{bucket_name}/{gcs_path} "
                  f"for image_id={image_id}")
            # Ack and move on; this is usually from earlier bad test messages
            return jsonify({"status": "missing-gcs-object"}), 200
    except Exception as e:
        print("Error checking blob existence:", e)
        return ("Internal error checking object", 500)

    # ---- Download content (now we know it exists) ----
    try:
        image_bytes = blob.download_as_bytes()
    except NotFound:
        print(f"GCS object not found at download: gs://{bucket_name}/{gcs_path} "
              f"for image_id={image_id}")
        return jsonify({"status": "missing-gcs-object"}), 200
    except Exception as e:
        print("Unexpected error downloading from GCS:", e)
        return ("Internal error downloading object", 500)

    # ---- EXIF extraction (will fail for txt / non-image, which is fine) ----
    exif_data = {}
    try:
        image = Image.open(BytesIO(image_bytes))
        exif_raw = image._getexif()
        if exif_raw:
            for tag, val in exif_raw.items():
                name = ExifTags.TAGS.get(tag, tag)
                exif_data[name] = val
    except Exception as e:
        print("EXIF extraction failed (likely non-image file):", e)

    # ---- Firestore update ----
    try:
        firestore_client.collection("images").document(image_id).update(
            {
                "exif": exif_data,
                "status": "ingested",
                "ingestedAt": datetime.now(timezone.utc),
            }
        )
        print(f"Firestore updated for image_id={image_id}")
    except Exception as e:
        print("Failed to update Firestore for image_id", image_id, ":", e)
        # Up to you: you can return 500 to force retry, or 200 to avoid loops.
        # For now, 500 so you notice if Firestore is broken:
        return ("Internal error updating Firestore", 500)

    # ---- Publish to embed-topic (non-fatal) ----
    try:
        pubsub_client.publish(
            embed_topic_path,
            data=str(payload).encode("utf-8"),
        )
        print(f"Published to embed topic for image_id={image_id}")
    except Exception as e:
        print("Failed to publish to embed topic:", e)
        # don't fail ingestion just because of embed step

    return jsonify({"status": "ok"}), 200


# Local testing entrypoint (ignored by Cloud Run)
if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")), debug=True)
