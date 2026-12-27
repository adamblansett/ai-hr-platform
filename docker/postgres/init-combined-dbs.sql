-- Initialize separate databases for ai-hr-platform (ai_hr_db) and ai-recruiter (ai_recruiter)
-- within the shared combined demo PostgreSQL instance.

CREATE EXTENSION IF NOT EXISTS vector;

SELECT 'CREATE DATABASE ai_recruiter'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'ai_recruiter')\gexec
