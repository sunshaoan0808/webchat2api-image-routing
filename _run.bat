@echo off
set PORT=8083
set STORAGE_BACKEND=json
cd /d C:\GA2\GenericAgent-Portable\GA\temp\webchat2api
C:\Users\Administrator\.local\bin\uv.EXE run python main.py > _server.log 2>&1
