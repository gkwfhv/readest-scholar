import type { NextApiRequest, NextApiResponse } from 'next';
import { validateUserAndToken } from '@/utils/access';
import {
  isScholarEmbeddingVector,
  SCHOLAR_EMBEDDING_BATCH_SIZE,
  SCHOLAR_EMBEDDING_UPSTREAM_MODEL,
} from '@/services/ai/scholarEmbedding';

export const config = { api: { bodyParser: { sizeLimit: '256kb' } } };

let activeRequests = 0;

export default async function handler(req: NextApiRequest, res: NextApiResponse) {
  res.setHeader('Cache-Control', 'no-store');
  if (req.method !== 'POST') {
    res.setHeader('Allow', 'POST');
    return res.status(405).json({ error: 'Method not allowed' });
  }
  const { user, token } = await validateUserAndToken(req.headers.authorization);
  if (!user || !token) return res.status(401).json({ error: 'Not authenticated' });

  const { texts } = (req.body ?? {}) as { texts?: unknown };
  if (
    !Array.isArray(texts) ||
    texts.length === 0 ||
    texts.length > SCHOLAR_EMBEDDING_BATCH_SIZE ||
    !texts.every((text) => typeof text === 'string' && text.trim().length > 0) ||
    texts.reduce((length, text) => length + text.length, 0) > 128_000
  ) {
    return res.status(400).json({ error: 'Invalid embedding texts' });
  }

  const baseUrl = process.env['SCHOLAR_EMBEDDING_BASE_URL']?.trim().replace(/\/+$/, '');
  if (!baseUrl) return res.status(503).json({ error: 'Server embedding is not configured' });
  if (activeRequests >= 3) return res.status(429).json({ error: 'Server embedding is busy' });

  activeRequests++;
  try {
    const response = await fetch(`${baseUrl}/embeddings`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        model: SCHOLAR_EMBEDDING_UPSTREAM_MODEL,
        input: texts,
        encoding_format: 'float',
      }),
      signal: AbortSignal.timeout(90_000),
      redirect: 'error',
    });
    if (!response.ok) throw new Error('Embedding backend rejected the request');
    const { data } = (await response.json()) as {
      data?: { index?: unknown; embedding?: unknown }[];
    };
    if (!Array.isArray(data) || data.length !== texts.length) {
      throw new Error('Invalid embedding response');
    }
    const embeddings: (number[] | undefined)[] = Array.from({ length: texts.length });
    for (const item of data) {
      const index = item?.index;
      if (
        typeof index !== 'number' ||
        !Number.isInteger(index) ||
        index < 0 ||
        index >= embeddings.length ||
        embeddings[index] ||
        !isScholarEmbeddingVector(item.embedding)
      ) {
        throw new Error('Invalid embedding vector');
      }
      embeddings[index] = item.embedding;
    }
    return res.status(200).json({ embeddings });
  } catch {
    return res.status(502).json({ error: 'Server embedding backend is unavailable' });
  } finally {
    activeRequests--;
  }
}
