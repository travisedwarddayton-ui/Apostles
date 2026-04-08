export const config = {
  port: parseInt(process.env.AGENT_PORT || '3100', 10),
  anthropicApiKey: process.env.ANTHROPIC_API_KEY || '',
  neo4jUri: process.env.NEO4J_URI || 'bolt://neo4j:7687',
  neo4jUser: process.env.NEO4J_USER || 'neo4j',
  neo4jPassword: process.env.NEO4J_PASSWORD || 'dio_dev_2026',
  mongoUri: process.env.MONGO_URI || 'mongodb://mongodb:27017',
  mongoDb: process.env.MONGO_DB || 'dio',
  fastapiUrl: process.env.FASTAPI_URL || 'http://web:8000',
  defaultModel: process.env.DEFAULT_MODEL || 'claude-sonnet-4-6',
  coordinatorModel: process.env.COORDINATOR_MODEL || 'claude-sonnet-4-6',
} as const
