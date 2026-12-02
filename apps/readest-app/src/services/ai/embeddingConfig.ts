import { isScholarReleaseBundle } from '@/services/environment';
import { SCHOLAR_EMBEDDING_MODEL_ID } from './scholarEmbedding';
import type { AISettings } from './types';

export const DEFAULT_OPENAI_EMBEDDING_MODEL = 'openai/text-embedding-3-small';

export function usesScholarEmbedding(settings: AISettings): boolean {
  return (
    settings.provider === 'openrouter' &&
    !settings.openrouterEmbeddingBaseUrl?.trim() &&
    !settings.openrouterEmbeddingModel?.trim() &&
    isScholarReleaseBundle()
  );
}

/** Indexes must belong to the same vector space as the active embedding service. */
export function embeddingIndexModelId(settings: AISettings, legacy = false): string {
  const defaultModel = legacy ? 'text-embedding-3-small' : DEFAULT_OPENAI_EMBEDDING_MODEL;
  if (settings.provider === 'ollama') return settings.ollamaEmbeddingModel || 'nomic-embed-text';
  if (settings.provider === 'ai-gateway') return settings.aiGatewayEmbeddingModel || defaultModel;
  if (usesScholarEmbedding(settings)) return SCHOLAR_EMBEDDING_MODEL_ID;
  const baseUrl = settings.openrouterEmbeddingBaseUrl?.trim().replace(/\/+$/, '');
  const modelId = settings.openrouterEmbeddingModel?.trim();
  return baseUrl
    ? `${baseUrl}#${modelId || DEFAULT_OPENAI_EMBEDDING_MODEL}`
    : modelId || defaultModel;
}
