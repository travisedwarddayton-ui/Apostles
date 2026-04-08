/**
 * Dio Agent Service — entry point.
 * Express server on port 3100 with custom tool-equipped agents.
 */

import express from 'express'
import { config } from './config.js'
import { router } from './server.js'
import { toolRegistry } from './orchestrator.js'
import { closeNeo4j } from './tools/neo4j.js'
import { closeMongo } from './tools/mongo.js'

const app = express()
app.use(express.json({ limit: '1mb' }))
app.use(router)

console.log(`[dio-agents] tools registered: ${toolRegistry.list().map((t) => t.name).join(', ')}`)

const server = app.listen(config.port, () => {
  console.log(`[dio-agents] listening on :${config.port}`)
  console.log(`[dio-agents] neo4j: ${config.neo4jUri}`)
  console.log(`[dio-agents] mongo: ${config.mongoUri}`)
  console.log(`[dio-agents] fastapi: ${config.fastapiUrl}`)
})

// Graceful shutdown
async function shutdown() {
  console.log('[dio-agents] shutting down...')
  server.close()
  await closeNeo4j()
  await closeMongo()
  process.exit(0)
}

process.on('SIGTERM', shutdown)
process.on('SIGINT', shutdown)
