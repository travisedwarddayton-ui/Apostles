from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # Neo4j (single database)
    neo4j_uri: str = "bolt://localhost:7687"
    neo4j_user: str = "neo4j"
    neo4j_password: str = "dio_dev_2026"

    # Redis (sessions)
    redis_url: str = "redis://localhost:6379/0"

    # App
    secret_key: str = "change-me-in-production"
    env: str = "development"

    # Microsoft OAuth
    microsoft_client_id: str = ""
    microsoft_client_secret: str = ""
    microsoft_redirect_uri: str = "http://localhost:8000/auth/callback/microsoft"

    # Google OAuth
    google_client_id: str = ""
    google_client_secret: str = ""
    google_redirect_uri: str = "http://localhost:8000/auth/callback/google"

    # MongoDB (document store for agents)
    mongo_uri: str = "mongodb://mongodb:27017"
    mongo_db: str = "dio"

    # Agent service
    agent_service_url: str = "http://agents:3100"

    class Config:
        env_file = ".env"


settings = Settings()
