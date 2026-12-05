import azure.functions as func
import os
import pandas as pd
import io
import json
import hashlib
import bcrypt
import jwt
import datetime
import logging
import urllib.request
from azure.storage.blob import BlobServiceClient

app = func.FunctionApp(http_auth_level=func.AuthLevel.ANONYMOUS)

JWT_SECRET = os.environ.get("JWT_SECRET", "fallback_secret_just_in_case")

# Helper function to connect to Cosmos DB
def get_cosmos_db():
    connection_string = os.environ["CosmosDBConnection"]
    from importlib import import_module
    CosmosClient = import_module("azure.cosmos").CosmosClient
    client = CosmosClient.from_connection_string(connection_string)
    return client.get_database_client("NutritionDB")

# ==========================================
# 1. EVENT GRID TRIGGER (Data Processing)
# ==========================================
@app.event_grid_trigger(arg_name="event")
def blob_event_trigger(event: func.EventGridEvent):
    event_data = event.get_json()
    blob_url = event_data.get('url', '')
    
    # Only process our specific CSV file
    if "All_Diets.csv" not in blob_url:
        logging.info(f"Ignoring event for {blob_url}")
        return

    logging.info(f"Processing file from Event Grid: {blob_url}")

    # 1. Securely download the file using the Connection String
    connect_str = os.environ["AzureWebJobsStorage"]
    blob_service_client = BlobServiceClient.from_connection_string(connect_str)
    container_client = blob_service_client.get_container_client("datasets")
    blob_client = container_client.get_blob_client("All_Diets.csv")
    
    # Download the file into memory
    blob_data = blob_client.download_blob().readall()

    # 2. Create a hash to check if we already processed this exact file
    file_hash = hashlib.md5(blob_data).hexdigest()
    
    db = get_cosmos_db()
    state_container = db.get_container_client("processingState")
    agg_container = db.get_container_client("aggregates")
    recipes_container = db.get_container_client("recipes")
    
    try:
        state_item = state_container.read_item(item="latest_file", partition_key="latest_file")
        if state_item.get("file_hash") == file_hash:
            logging.info("File has not changed (hash match). Skipping processing.")
            return
    except Exception:
        logging.info("No previous state found. Processing for the first time...")
        
    # 3. DATA CLEANING
    logging.info("Starting data cleaning...")
    df = pd.read_csv(io.BytesIO(blob_data))
    df = df.dropna().drop_duplicates()
    
    # 4. RESULT CALCULATION
    logging.info("Calculating aggregates...")
    avg_macros = df.groupby('Diet_type')[['Protein(g)', 'Carbs(g)', 'Fat(g)']].mean()
    result = avg_macros.reset_index().to_dict(orient='records')
    
    # 5. SAVE TO CACHE
    dashboard_data = {
        "id": "dashboard_metrics",
        "total_recipes": len(df),
        "avg_macros": result
    }
    agg_container.upsert_item(dashboard_data)
    logging.info("Dashboard metrics saved to cache.")
    
    # 6. SAVE RECIPES
    logging.info("Saving individual recipes for search...")
    for index, row in df.iterrows():
        recipe_item = row.to_dict()
        recipe_item['id'] = str(index)
        recipe_item['dietType'] = recipe_item.get('Diet_type', 'unknown')
        recipe_item = json.loads(json.dumps(recipe_item, default=str))
        recipes_container.upsert_item(recipe_item)
        
    # 7. UPDATE STATE
    state_container.upsert_item({
        "id": "latest_file", 
        "file_hash": file_hash
    })
    logging.info("Processing complete! Saved to Cosmos DB.")

# ==========================================
# 2. HTTP TRIGGERS (Auth, API, etc.)
# ==========================================
@app.route(route="get_nutrition_data")
def get_nutrition_data(req: func.HttpRequest) -> func.HttpResponse:
    try:
        db = get_cosmos_db()
        agg_container = db.get_container_client("aggregates")
        cached_data = agg_container.read_item(item="dashboard_metrics", partition_key="dashboard_metrics")
        
        cached_data.pop('_rid', None)
        cached_data.pop('_self', None)
        cached_data.pop('_etag', None)
        cached_data.pop('_attachments', None)
        cached_data.pop('_ts', None)
        
        return func.HttpResponse(json.dumps(cached_data), mimetype="application/json", status_code=200)
    except Exception as e:
        return func.HttpResponse(f"Error fetching cached data: {str(e)}", status_code=500)

@app.route(route="register", methods=["POST"])
def register(req: func.HttpRequest) -> func.HttpResponse:
    try:
        req_body = req.get_json()
        email = req_body.get('email')
        password = req_body.get('password')
        name = req_body.get('name', 'User')

        if not email or not password:
            return func.HttpResponse("Email and password are required.", status_code=400)

        db = get_cosmos_db()
        users_container = db.get_container_client("users")
        query = f"SELECT * FROM c WHERE c.email = '{email}'"
        existing_users = list(users_container.query_items(query=query, enable_cross_partition_query=True))
        if existing_users:
            return func.HttpResponse("User already exists.", status_code=400)

        salt = bcrypt.gensalt()
        hashed_password = bcrypt.hashpw(password.encode('utf-8'), salt).decode('utf-8')

        new_user = {
            "id": email, "userId": email, "email": email, "name": name, "password_hash": hashed_password
        }
        users_container.upsert_item(new_user)
        return func.HttpResponse(json.dumps({"message": "User registered successfully!"}), status_code=201, mimetype="application/json")
    except Exception as e:
        return func.HttpResponse(f"Error: {str(e)}", status_code=500)

@app.route(route="login", methods=["POST"])
def login(req: func.HttpRequest) -> func.HttpResponse:
    try:
        req_body = req.get_json()
        email = req_body.get('email')
        password = req_body.get('password')

        db = get_cosmos_db()
        users_container = db.get_container_client("users")
        query = f"SELECT * FROM c WHERE c.email = '{email}'"
        items = list(users_container.query_items(query=query, enable_cross_partition_query=True))
        
        if not items:
            return func.HttpResponse("ERROR: User not found in database.", status_code=401)
            
        user = items[0]
        is_valid = bcrypt.checkpw(password.encode('utf-8'), user['password_hash'].encode('utf-8'))
        if not is_valid:
            return func.HttpResponse("ERROR: Incorrect password.", status_code=401)

        token = jwt.encode({
            'userId': user['userId'], 'email': user['email'], 'name': user['name'],
            'exp': datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=24)
        }, JWT_SECRET, algorithm='HS256')

        return func.HttpResponse(json.dumps({"token": token, "name": user['name']}), status_code=200, mimetype="application/json")
    except Exception as e:
        return func.HttpResponse(f"ERROR: {str(e)}", status_code=500)

@app.route(route="recipes", methods=["GET"])
def get_recipes(req: func.HttpRequest) -> func.HttpResponse:
    try:
        keyword = req.params.get('q', '')
        diet_type = req.params.get('diet', '')
        page = int(req.params.get('page', 1))
        limit = int(req.params.get('limit', 10))
        offset = (page - 1) * limit

        db = get_cosmos_db()
        recipes_container = db.get_container_client("recipes")

        query = "SELECT * FROM c WHERE 1=1"
        parameters = []

        if keyword:
            query += " AND CONTAINS(LOWER(c.Recipe_name), LOWER(@keyword))"
            parameters.append({"name": "@keyword", "value": keyword})
        if diet_type:
            query += " AND c.dietType = @diet"
            parameters.append({"name": "@diet", "value": diet_type})

        query += f" OFFSET {offset} LIMIT {limit}"
        items = list(recipes_container.query_items(query=query, parameters=parameters, enable_cross_partition_query=True))

        for item in items:
            item.pop('_rid', None); item.pop('_self', None); item.pop('_etag', None); item.pop('_attachments', None); item.pop('_ts', None)

        return func.HttpResponse(json.dumps({"page": page, "limit": limit, "results": items}), mimetype="application/json", status_code=200)
    except Exception as e:
        return func.HttpResponse(f"Error: {str(e)}", status_code=500)