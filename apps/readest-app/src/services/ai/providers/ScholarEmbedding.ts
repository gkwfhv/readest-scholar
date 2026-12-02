import type { EmbeddingModel } from 'ai';
import { getAPIBaseUrl } from '@/services/environment';
import { getRuntimeConfig } from '@/services/runtimeConfig';
import { getAccessToken } from '@/utils/access';
import {
  isScholarEmbeddingVector,
  SCHOLAR_EMBEDDING_BATCH_SIZE,
  SCHOLAR_EMBEDDING_MODEL_ID,
} from '../scholarEmbedding';
import { getAIFetch } from '../utils/httpFetch';

export function createScholarEmbeddingModel(): EmbeddingModel {
  return {
    specificationVersion: 'v3',
    provider: 'readest-scholar',
    modelId: SCHOLAR_EMBEDDING_MODEL_ID,
    maxEmbeddingsPerCall: SCHOLAR_EMBEDDING_BATCH_SIZE,
    supportsParallelCalls: false,

    async doEmbed({ values, abortSignal }) {
      const runtime = getRuntimeConfig();
      if (!runtime?.selfHosted || !runtime.apiBaseUrl) {
        throw new Error(
          'Connect to a self-hosted Readest Scholar server to use its embedding model.',
        );
      }
      const apiBase = getAPIBaseUrl();
      const token = await getAccessToken();
      if (!token || getAPIBaseUrl() !== apiBase) {
        throw new Error('Sign in to your Readest Scholar server to use its embedding model.');
      }
      const response = await getAIFetch()(`${apiBase}/scholar/ai/embeddings`, {
        method: 'POST',
        headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
        body: JSON.stringify({ texts: values }),
        signal: abortSignal,
        redirect: 'error',
      });
      if (!response.ok) {
        throw new Error(`Readest Scholar embedding service returned HTTP ${response.status}.`);
      }
      const { embeddings } = (await response.json()) as { embeddings?: unknown };
      if (
        !Array.isArray(embeddings) ||
        embeddings.length !== values.length ||
        !embeddings.every(isScholarEmbeddingVector)
      ) {
        throw new Error('Readest Scholar returned invalid embedding vectors.');
      }
      return { embeddings, warnings: [] };
    },
  };
}
