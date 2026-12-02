export const SCHOLAR_EMBEDDING_MODEL_ID = 'scholar/bge-m3';
export const SCHOLAR_EMBEDDING_UPSTREAM_MODEL = 'openai/text-embedding-3-small';
export const SCHOLAR_EMBEDDING_BATCH_SIZE = 16;
export const SCHOLAR_EMBEDDING_DIMENSIONS = 1024;

export function isScholarEmbeddingVector(value: unknown): value is number[] {
  return (
    Array.isArray(value) &&
    value.length === SCHOLAR_EMBEDDING_DIMENSIONS &&
    value.every((entry) => typeof entry === 'number' && Number.isFinite(entry))
  );
}
