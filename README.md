# Photo Memory Finder

**Team Members** - Rahul Shetty, Sangram More

**Description** – Photo Memory Finder is a cloud-based photo memory service that lets users find photos from archives by describing scenes/objects/events to instantly find matching photos.

## Technology/Tools - 

* Google Cloud Platform (GCP) Project with billing enabled.
* Pinecone Account (Free tier works).
* Local Tools installed:
* gcloud CLI
* firebase CLI
* python 3
* npm / node

## Deployment Guide - 

### Part 1: Backend Infrastructure Setup

* Enable GCP APIs:
```bash
    gcloud services enable \
      run.googleapis.com \
      firestore.googleapis.com \
      storage.googleapis.com \
      pubsub.googleapis.com \
      aiplatform.googleapis.com \
      cloudbuild.googleapis.com
```

### Part 2: Create Resources

* GCS Bucket: Create a bucket (e.g. pmf-photos).

* Firestore: Create a database and a collection within it (e.g. images) in "Native Mode".

* Pub/Sub Topics: Create two topics: pmf-upload-topic and pmf-embed-topic.

* Pinecone Index: Create an index named pmf-index with dimensions 1408 and metric Cosine.

### Part 3: Environment Variables
* Note down the Pinecone API Key and Host URL.

### Part 4: Deploy Backend Services (Cloud Run)

Navigate to each service directory and deploy.

1. Upload API

Receives images and saves them to GCS.
```bash
cd upload_api
gcloud run deploy upload-api \
  --source . \
  --region us-central1 \
  --allow-unauthenticated \
  --set-env-vars PMF_BUCKET_NAME="YOUR_BUCKET_NAME",PMF_UPLOAD_TOPIC="pmf-upload-topic"
```

2. Ingest Worker

Extracts metadata (triggered by Upload API via Pub/Sub).
```bash
cd ingest_worker
gcloud run deploy ingest-worker \
  --source . \
  --region us-central1 \
  --no-allow-unauthenticated \
  --set-env-vars PMF_EMBED_TOPIC="pmf-embed-topic"
```

Connect Pub/Sub: Add a subscription to pmf-upload-topic that pushes to this service URL.

3. Embed Worker

Generates AI embeddings (triggered by Ingest Worker).
```bash
cd embed_worker
gcloud run deploy embed-worker \
  --source . \
  --region us-central1 \
  --no-allow-unauthenticated \
  --memory 2Gi \
  --set-env-vars PINECONE_API_KEY="YOUR_KEY",PINECONE_INDEX_HOST="YOUR_HOST"
```

Connect Pub/Sub: Add a subscription to pmf-embed-topic that pushes to this service URL.

4. Search API

Handles queries and reranking.
```bash
cd search_api
gcloud run deploy search-api \
  --source . \
  --region us-central1 \
  --allow-unauthenticated \
  --set-env-vars PINECONE_API_KEY="YOUR_KEY",PINECONE_INDEX_HOST="YOUR_HOST",PMF_BUCKET_NAME="YOUR_BUCKET_NAME"
```

### Part 5: Deploy Frontend (Firebase)

Configure:
Edit public/index.html and update the UPLOAD_API_URL and SEARCH_API_URL constants with the URLs from your deployed Cloud Run services.

Deploy:
```bash
firebase login
firebase init hosting  # Here you select your project from dropdown
firebase deploy --only hosting
```

Run:
Open the hosting URL provided by the Firebase CLI output.

## How to Use

* Open the Web App.

* **Upload**: Go to the "Upload" tab and select an image. Wait ~20 seconds for the background workers to process it.

* **Search**: Go to the "Search" tab and type a description (e.g., "A snowy mountains").

* **Results**: The system will display relevant images ranked by AI confidence.

## Maintenance

Clear Data: To clear log data for the workers use the following command - 
```bash
gcloud pubsub subscriptions seek <topic name> --time=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
```
Logs: Check Cloud Run logs in the GCP Console for debugging errors.