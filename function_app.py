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
from azure.storage.blob import BlobServiceClient

app = func.FunctionApp(http_auth_level=func.AuthLevel.ANONYMOUS)

# Secret key for JWT (In a real production app, store this in Azure Environment Variables)
JWT_SECRET = "super_secret_key_for_phase3_change_this"

# Helper function to connect to Cosmos DB
def get_cosmos_db():
    connection_string = os.environ["CosmosDBConnection"]
    from importlib import import_module

    CosmosClient = import_module("azure.cosmos").CosmosClient
    client = CosmosClient.from_connection_string(connection_string)
    return client.get_database_client("NutritionDB")

# ==========================================
# 1. BLOB TRIGGER (The Heavy Lifter)
# ==========================================
# This runs ONLY when All_Diets.csv is updated
@app.blob_trigger(arg_name="myblob", path="datasets/All_Diets.csv", 
                  connection="AzureWebJobsStorage",
                  source="EventGrid")
def process_diet_file(myblob: func.InputStream):
    print(f"Blob trigger fired for: {myblob.name}")
    
    # 1. Read the file and create a hash (fingerprint) of it
    blob_data = myblob.read()
    file_hash = hashlib.md5(blob_data).hexdigest()
    
    db = get_cosmos_db()
    state_container = db.get_container_client("processingState")
    agg_container = db.get_container_client("aggregates")
    recipes_container = db.get_container_client("recipes")
    
    # 2. CACHE CHECK: If the file hash hasn't changed, skip processing completely
    try:
        state_item = state_container.read_item(item="latest_file", partition_key="latest_file")
        if state_item.get("file_hash") == file_hash:
            print("File has not changed. Skipping data cleaning and calculations.")
            return
    except Exception:
        print("No previous state found. Processing for the first time...")
        
    # 3. DATA CLEANING (Only runs if file changed)
    print("Starting data cleaning...")
    df = pd.read_csv(io.BytesIO(blob_data))
    df = df.dropna().drop_duplicates()
    
    # 4. RESULT CALCULATION
    print("Calculating aggregates...")
    avg_macros = df.groupby('Diet_type')[['Protein(g)', 'Carbs(g)', 'Fat(g)']].mean()
    result = avg_macros.reset_index().to_dict(orient='records')
    
    # 5. SAVE TO CACHE (Cosmos DB)
    dashboard_data = {
        "id": "dashboard_metrics",
        "total_recipes": len(df),
        "avg_macros": result
    }
    agg_container.upsert_item(dashboard_data)
    print("Dashboard metrics saved to cache.")
    
    # 6. SAVE RECIPES (For Phase 3 search/pagination)
    print("Saving individual recipes for search...")
    for index, row in df.iterrows():
        recipe_item = row.to_dict()
        recipe_item['id'] = str(index)
        recipe_item['dietType'] = recipe_item.get('Diet_type', 'unknown')
        
        # Convert numpy types to standard Python types so Cosmos DB can read it
        recipe_item = json.loads(json.dumps(recipe_item, default=str))
        
        recipes_container.upsert_item(recipe_item)
        
    # 7. UPDATE STATE (So we know this version is processed)
    state_container.upsert_item({
        "id": "latest_file", 
        "file_hash": file_hash
    })
    print("Processing complete!")


# ==========================================
# 2. HTTP TRIGGER (The Fast Cached API)
# ==========================================
@app.route(route="get_nutrition_data")
def get_nutrition_data(req: func.HttpRequest) -> func.HttpResponse:
    try:
        # Instead of reading the CSV, we just read 1 document from Cosmos DB
        db = get_cosmos_db()
        agg_container = db.get_container_client("aggregates")
        
        # Fetch the cached data
        cached_data = agg_container.read_item(item="dashboard_metrics", partition_key="dashboard_metrics")
        
        # Clean up Cosmos DB system properties before sending to frontend
        cached_data.pop('_rid', None)
        cached_data.pop('_self', None)
        cached_data.pop('_etag', None)
        cached_data.pop('_attachments', None)
        cached_data.pop('_ts', None)
        
        return func.HttpResponse(
             json.dumps(cached_data),
             mimetype="application/json",
             status_code=200
        )
        
    except Exception as e:
        return func.HttpResponse(
             f"Error fetching cached data: {str(e)}", 
             status_code=500
        )

# ==========================================
# 3. AUTHENTICATION: REGISTER
# ==========================================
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

        # Check if user already exists
        query = f"SELECT * FROM c WHERE c.email = '{email}'"
        existing_users = list(users_container.query_items(query=query, enable_cross_partition_query=True))
        if existing_users:
            return func.HttpResponse("User already exists.", status_code=400)

        # Hash the password securely
        salt = bcrypt.gensalt()
        hashed_password = bcrypt.hashpw(password.encode('utf-8'), salt).decode('utf-8')

        # Save to Cosmos DB
        new_user = {
            "id": email,
            "userId": email,
            "email": email,
            "name": name,
            "password_hash": hashed_password
        }
        users_container.upsert_item(new_user)

        return func.HttpResponse(json.dumps({"message": "User registered successfully!"}), status_code=201, mimetype="application/json")
    except Exception as e:
        return func.HttpResponse(f"Error: {str(e)}", status_code=500)

# ==========================================
# 4. AUTHENTICATION: LOGIN
# ==========================================
@app.route(route="login", methods=["POST"])
def login(req: func.HttpRequest) -> func.HttpResponse:
    try:
        req_body = req.get_json()
        email = req_body.get('email')
        password = req_body.get('password')

        logging.info(f"Login attempt for email: [{email}]")

        db = get_cosmos_db()
        users_container = db.get_container_client("users")

        # Use a query instead of read_item to avoid Partition Key mismatches
        query = f"SELECT * FROM c WHERE c.email = '{email}'"
        items = list(users_container.query_items(query=query, enable_cross_partition_query=True))
        
        if not items:
            logging.warning(f"User not found in database: [{email}]")
            return func.HttpResponse("ERROR: User not found in database.", status_code=401)
            
        user = items[0]
        logging.info("User found. Verifying password...")

        # Verify password
        is_valid = bcrypt.checkpw(password.encode('utf-8'), user['password_hash'].encode('utf-8'))
        
        if not is_valid:
            logging.warning("Password verification failed.")
            return func.HttpResponse("ERROR: Incorrect password.", status_code=401)

        logging.info("Password verified successfully. Generating token.")
        
        # Generate Token
        token = jwt.encode({
            'userId': user['userId'],
            'email': user['email'],
            'name': user['name'],
            'exp': datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=24)
        }, JWT_SECRET, algorithm='HS256')

        return func.HttpResponse(
            json.dumps({"token": token, "name": user['name']}),
            status_code=200,
            mimetype="application/json"
        )
    except Exception as e:
        logging.error(f"Unexpected error: {str(e)}")
        return func.HttpResponse(f"ERROR: {str(e)}", status_code=500)

# ==========================================
# 5. DATA INTERACTION: RECIPES (Search, Filter, Paginate)
# ==========================================
@app.route(route="recipes", methods=["GET"])
def get_recipes(req: func.HttpRequest) -> func.HttpResponse:
    try:
        # Get query parameters
        keyword = req.params.get('q', '')
        diet_type = req.params.get('diet', '')
        page = int(req.params.get('page', 1))
        limit = int(req.params.get('limit', 10))
        offset = (page - 1) * limit

        db = get_cosmos_db()
        recipes_container = db.get_container_client("recipes")

        # Build the dynamic SQL query
        query = "SELECT * FROM c WHERE 1=1"
        parameters = []

        # Keyword search on Recipe_name (adjust field if yours is named differently, e.g. 'Recipe_name' or 'recipe_name')
        if keyword:
            query += " AND CONTAINS(LOWER(c.Recipe_name), LOWER(@keyword))"
            parameters.append({"name": "@keyword", "value": keyword})
        
        if diet_type:
            query += " AND c.dietType = @diet"
            parameters.append({"name": "@diet", "value": diet_type})

        # Add pagination
        query += f" OFFSET {offset} LIMIT {limit}"

        # Execute query
        items = list(recipes_container.query_items(
            query=query,
            parameters=parameters,
            enable_cross_partition_query=True
        ))

        # Clean up Cosmos DB system properties
        for item in items:
            item.pop('_rid', None)
            item.pop('_self', None)
            item.pop('_etag', None)
            item.pop('_attachments', None)
            item.pop('_ts', None)

        return func.HttpResponse(
            json.dumps({"page": page, "limit": limit, "results": items}),
            mimetype="application/json",
            status_code=200
        )
    except Exception as e:
        return func.HttpResponse(f"Error: {str(e)}", status_code=500)

# ==========================================
# 6. EVENT GRID TRIGGER (Bridge for Flex Consumption)
# ==========================================
@app.event_grid_trigger(arg_name="event")
def blob_event_trigger(event: func.EventGridEvent):
    logging.info('Python EventGrid trigger processed an event: %s', event.get_json())
    # This function simply logs the event, which proves the Event Grid
    # subscription is working. You can optionally call your processing
    # logic from here if needed.