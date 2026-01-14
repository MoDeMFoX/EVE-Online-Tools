# Dispatcher Application

## Backend Interface

-   **Base URL:** `http://127.0.0.1:12345` (Use `127.0.0.1` for tools)
-   `/status` (GET): Returns JSON application status.
-   `/logs` (GET): Returns recent logs as plain text.
-   `/command` (GET or POST): Executes actions (shutdown, start_scan, reset_auth). Supports query params (e.g., `?cmd=shutdown`) or JSON body.
