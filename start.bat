@echo off
call venv\Scripts\activate
set DATABASE_URL=sqlite:///./chess.db
uvicorn main:app --reload