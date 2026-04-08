/**
 * MongoDB tools — agents read/write documents (profiles, study plans, etc.)
 */

import { MongoClient, Db, type Sort } from 'mongodb'
import { defineTool } from 'open-multi-agent'
import { z } from 'zod'
import { config } from '../config.js'

let client: MongoClient | null = null
let db: Db | null = null

export async function getMongoDb(): Promise<Db> {
  if (!db) {
    client = new MongoClient(config.mongoUri)
    await client.connect()
    db = client.db(config.mongoDb)
  }
  return db
}

export async function closeMongo(): Promise<void> {
  if (client) {
    await client.close()
    client = null
    db = null
  }
}

export const mongoReadTool = defineTool({
  name: 'mongo_read',
  description: `Read documents from MongoDB. Collections:
  - conversation_history: {student_email, role, content, timestamp}
  - student_profiles: {email, preferences, onboarding_complete}
  - study_plans: {student_email, plan, created_at, status}
  - campus_data: {university_domain, type, data, updated_at}
  - notification_log: {student_email, type, content, sent_at, read}
Always filter by student_email for data isolation.`,
  inputSchema: z.object({
    collection: z.string().describe('Collection name'),
    filter: z.record(z.unknown()).describe('MongoDB filter query'),
    limit: z.number().optional().describe('Max documents to return (default 20)'),
    sort: z.record(z.number()).optional().describe('Sort spec, e.g. {"timestamp": -1}'),
  }),
  execute: async ({ collection, filter, limit, sort }) => {
    try {
      const mdb = await getMongoDb()
      const cursor = mdb.collection(collection).find(filter).limit(limit ?? 20)
      if (sort) cursor.sort(sort as Sort)
      const docs = await cursor.toArray()
      return { data: JSON.stringify(docs, null, 2) }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      return { data: `MongoDB read error: ${msg}`, isError: true }
    }
  },
})

export const mongoWriteTool = defineTool({
  name: 'mongo_write',
  description: `Write a document to MongoDB. Used for saving study plans, conversation history, campus data, notification logs, etc.`,
  inputSchema: z.object({
    collection: z.string().describe('Collection name'),
    document: z.record(z.unknown()).describe('Document to insert'),
  }),
  execute: async ({ collection, document }) => {
    try {
      const mdb = await getMongoDb()
      const result = await mdb.collection(collection).insertOne({
        ...document,
        _created_at: new Date(),
      })
      return { data: JSON.stringify({ insertedId: result.insertedId.toString() }) }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      return { data: `MongoDB write error: ${msg}`, isError: true }
    }
  },
})
