from pydantic_settings import BaseSettings


class Settings(BaseSettings):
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

    # Agent service
    agent_service_url: str = "http://agents:3100"

    # FalkorDB (per-student database isolation)
    falkor_host: str = 'localhost'
    falkor_port: int = 6379
    falkor_password: str = ''
    falkor_db_prefix: str = 'student_'

    # MongoDB (student registry — identity, OAuth tokens, sync state)
    mongo_uri: str = 'mongodb://mongodb:27017'
    mongo_db: str = 'dio'
    mongo_students_collection: str = 'students'

    class Config:
        env_file = ".env"


settings = Settings()
