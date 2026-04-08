/**
 * MongoDB-backed MemoryStore implementation.
 * Persists agent shared memory across restarts.
 */

import type { MemoryStore, MemoryEntry } from 'open-multi-agent'
import { getMongoDb } from '../tools/mongo.js'

const COLLECTION = 'agent_shared_memory'

export class MongoMemoryStore implements MemoryStore {
  async get(key: string): Promise<MemoryEntry | null> {
    const db = await getMongoDb()
    const doc = await db.collection(COLLECTION).findOne({ key })
    if (!doc) return null
    return {
      key: doc.key as string,
      value: doc.value as string,
      metadata: doc.metadata as Record<string, unknown> | undefined,
      createdAt: doc.createdAt as Date,
    }
  }

  async set(key: string, value: string, metadata?: Record<string, unknown>): Promise<void> {
    const db = await getMongoDb()
    await db.collection(COLLECTION).updateOne(
      { key },
      { $set: { key, value, metadata, createdAt: new Date() } },
      { upsert: true },
    )
  }

  async delete(key: string): Promise<void> {
    const db = await getMongoDb()
    await db.collection(COLLECTION).deleteOne({ key })
  }

  async list(): Promise<MemoryEntry[]> {
    const db = await getMongoDb()
    const docs = await db.collection(COLLECTION).find({}).toArray()
    return docs.map((doc) => ({
      key: doc.key as string,
      value: doc.value as string,
      metadata: doc.metadata as Record<string, unknown> | undefined,
      createdAt: doc.createdAt as Date,
    }))
  }

  async clear(): Promise<void> {
    const db = await getMongoDb()
    await db.collection(COLLECTION).deleteMany({})
  }
}
