import requests
import json
import os
import webbrowser
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
import base64
import secrets
from config import CLIENT_ID, CLIENT_SECRET, CALLBACK_URL, SCOPES

TOKEN_FILE = ".cache/token.json"

class AuthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        query = parse_qs(urlparse(self.path).query)
        if 'code' in query:
            self.server.auth_code = query['code'][0]
            self.send_response(200)
            self.send_header('Content-type', 'text/html')
            self.end_headers()
            self.wfile.write(b"<h1>Authentication Successful!</h1><p>You can close this window now.</p>")
        else:
            self.send_response(400)
            self.end_headers()

def get_new_token():
    state = secrets.token_urlsafe(16)
    auth_url = (
        f"https://login.eveonline.com/v2/oauth/authorize/?"
        f"response_type=code&redirect_uri={CALLBACK_URL}&"
        f"client_id={CLIENT_ID}&scope={' '.join(SCOPES)}&state={state}"
    )
    
    print(f"Opening browser for EVE SSO...")
    webbrowser.open(auth_url)
    
    server = HTTPServer(('127.0.0.1', 3000), AuthHandler)
    server.auth_code = None
    print("Waiting for EVE SSO callback on http://127.0.0.1:3000/callback ...")
    while not server.auth_code:
        server.handle_request()
    
    # Exchange code for token
    auth_header = base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
    response = requests.post(
        "https://login.eveonline.com/v2/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": server.auth_code,
        },
        headers={
            "Authorization": f"Basic {auth_header}",
            "Content-Type": "application/x-www-form-urlencoded",
            "Host": "login.eveonline.com"
        }
    )
    
    token_data = response.json()
    os.makedirs(".cache", exist_ok=True)
    with open(TOKEN_FILE, 'w') as f:
        json.dump(token_data, f)
    print("Tokens saved successfully.")
    return token_data

def refresh_token(old_token_data):
    auth_header = base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
    response = requests.post(
        "https://login.eveonline.com/v2/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": old_token_data['refresh_token'],
        },
        headers={
            "Authorization": f"Basic {auth_header}",
            "Content-Type": "application/x-www-form-urlencoded",
            "Host": "login.eveonline.com"
        }
    )
    if response.status_code != 200:
        return get_new_token()
    
    token_data = response.json()
    with open(TOKEN_FILE, 'w') as f:
        json.dump(token_data, f)
    return token_data

def get_access_token():
    if not os.path.exists(TOKEN_FILE):
        return get_new_token()['access_token']
    
    with open(TOKEN_FILE, 'r') as f:
        token_data = json.load(f)
    
    # Simple check if expired (ESI tokens last 20 mins)
    # We'll just refresh to be safe, or you can check timestamps
    return refresh_token(token_data)['access_token']

if __name__ == "__main__":
    get_new_token()
