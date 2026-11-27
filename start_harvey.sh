#!/bin/bash

# Harvey AI - Startup Script
# This script starts the backend server and opens the web client

# Change to the project directory
cd "$(dirname "$0")"

echo "🤖 Starting Harvey AI..."

# Check if backend virtual environment exists
if [ ! -d "backend/venv" ]; then
    echo "❌ Virtual environment not found. Please run the install script first."
    exit 1
fi

# Only one Harvey can use the GPU at a time: stop Harvey Voice (PersonaPlex) if it's running
if pgrep -f "python -m moshi[.]server" > /dev/null 2>&1; then
    echo "Harvey Voice is running - shutting it down to free the GPU..."
    pkill -TERM -f "python -m moshi[.]server"
    for i in $(seq 1 15); do pgrep -f "python -m moshi[.]server" > /dev/null 2>&1 || break; sleep 1; done
    pkill -KILL -f "python -m moshi[.]server" 2>/dev/null
fi

# Start the backend server in the background
echo "🚀 Starting backend server..."
cd backend
source venv/bin/activate
python main.py > /tmp/harvey_server.log 2>&1 &
SERVER_PID=$!
echo "✅ Backend server started (PID: $SERVER_PID)"

# Wait a moment for the server to start
sleep 3

# Wait for server to be ready, then open browser
echo "Waiting for server..."
cd ..
for i in $(seq 1 15); do
    if curl -s http://localhost:8765/health > /dev/null 2>&1; then
        break
    fi
    sleep 1
done

# Get local IP for network access
LOCAL_IP=$(hostname -I 2>/dev/null | awk '{print $1}')

echo ""
echo "Harvey iO is ready!"
echo "  Local:   http://localhost:8765"
if [ -n "$LOCAL_IP" ]; then
    echo "  Network: https://${LOCAL_IP}:8765"
fi
echo "  Logs:    /tmp/harvey_server.log"
echo "  Stop:    kill $SERVER_PID"
echo ""

# Open browser to localhost (serves the web UI directly)
echo "Opening browser..."
xdg-open "http://localhost:8765" 2>/dev/null || \
    firefox "http://localhost:8765" 2>/dev/null || \
    google-chrome "http://localhost:8765" 2>/dev/null || \
    chromium "http://localhost:8765" 2>/dev/null

# Keep script running and show server PID
echo $SERVER_PID > /tmp/harvey_server.pid
