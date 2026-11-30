import { embed, embedMany } from 'ai';
import { aiStore } from './storage/aiStore';
import { runBookAiWork } from './bookAiWork';
import { chunkSection, extractTextFromDocument } from './utils/chunker';
import { withRetryAndTimeout, AI_TIMEOUTS, AI_RETRY_CONFIGS } from './utils/retry';
import { getAIProvider } from './providers';
import { embeddingIndexModelId } from './embeddingConfig';
import { aiLogger } from './logger';
import { stubTranslation as _ } from '@/utils/misc';
import type { AISettings, TextChunk, ScoredChunk, EmbeddingProgress, BookIndexMeta } from './types';

interface SectionItem {
  id: string;
  size: number;
  linear: string;
  createDocument: () => Promise<Document>;
}

interface TOCItem {
  id: number;
  label: string;
  href?: string;
}

export interface BookDocType {
  sections?: SectionItem[];
  toc?: TOCItem[];
  metadata?: { title?: string | { [key: string]: string }; author?: string | { name?: string } };
}

// A bm25-only meta is written when embedding fails for a PDF. Treating it as
// indexed makes every later index attempt a no-op, so the book never recovers.
const DEGRADED_EMBEDDING_MODEL = 'bm25-only';

// The whole book used to go out as one embeddings POST, which blows the
// per-request timeout once a PDF has a few hundred chunks.
const EMBEDDING_BATCH_SIZE = 32;

export async function isBookIndexed(
  bookHash: string,
  pdfPageSections = false,
  embeddingModel?: string,
): Promise<boolean> {
  const meta = await aiStore.getMeta(bookHash);
  const indexed =
    !!meta &&
    meta.totalChunks > 0 &&
    meta.embeddingModel !== DEGRADED_EMBEDDING_MODEL &&
    (!embeddingModel || meta.embeddingModel === embeddingModel) &&
    (!pdfPageSections || meta.pageNumberScheme === 'pdf-section');
  aiLogger.rag.isIndexed(bookHash, indexed);
  return indexed;
}

function extractTitle(metadata?: BookDocType['metadata']): string {
  if (!metadata?.title) return 'Unknown Book';
  if (typeof metadata.title === 'string') return metadata.title;
  return (
    metadata.title['en'] ||
    metadata.title['default'] ||
    Object.values(metadata.title)[0] ||
    'Unknown Book'
  );
}

function extractAuthor(metadata?: BookDocType['metadata']): string {
  if (!metadata?.author) return 'Unknown Author';
  if (typeof metadata.author === 'string') return metadata.author;
  return metadata.author.name || 'Unknown Author';
}

function getChapterTitle(toc: TOCItem[] | undefined, sectionIndex: number): string {
  if (!toc || toc.length === 0) return `Section ${sectionIndex + 1}`;
  for (let i = toc.length - 1; i >= 0; i--) {
    if (toc[i]!.id <= sectionIndex) return toc[i]!.label;
  }
  return toc[0]?.label || `Section ${sectionIndex + 1}`;
}

export async function indexBook(
  bookDoc: BookDocType,
  bookHash: string,
  settings: AISettings,
  onProgress?: (progress: EmbeddingProgress) => void,
  pdfPageSections = false,
): Promise<void> {
  return runBookAiWork(bookHash, (_signal, assertCurrent) =>
    indexBookInner(bookDoc, bookHash, settings, onProgress, pdfPageSections, assertCurrent),
  );
}

async function indexBookInner(
  bookDoc: BookDocType,
  bookHash: string,
  settings: AISettings,
  onProgress: ((progress: EmbeddingProgress) => void) | undefined,
  pdfPageSections: boolean,
  assertCurrent: () => void,
): Promise<void> {
  const startTime = Date.now();
  const title = extractTitle(bookDoc.metadata);

  let embeddingModelName = embeddingIndexModelId(settings, true);
  if (await isBookIndexed(bookHash, pdfPageSections, embeddingModelName)) return;
  let previousIndex = await aiStore.getMeta(bookHash);
  assertCurrent();
  // Old PDF indexes used estimated pages and must never provide physical citations.
  if (pdfPageSections && previousIndex && previousIndex.pageNumberScheme !== 'pdf-section') {
    await aiStore.clearBook(bookHash);
    previousIndex = null;
  }

  aiLogger.rag.indexStart(bookHash, title);
  const provider = getAIProvider(settings);
  const sections = bookDoc.sections || [];
  const toc = bookDoc.toc || [];

  // calculate cumulative character sizes like toc.ts does
  const sizes = sections.map((s) => (s.linear !== 'no' && s.size > 0 ? s.size : 0));
  let cumulative = 0;
  const cumulativeSizes = sizes.map((size) => {
    const current = cumulative;
    cumulative += size;
    return current;
  });

  try {
    onProgress?.({ current: 0, total: 1, phase: 'chunking' });
    aiLogger.rag.indexProgress('chunking', 0, sections.length);
    const allChunks: TextChunk[] = [];

    for (let i = 0; i < sections.length; i++) {
      assertCurrent();
      const section = sections[i]!;
      try {
        const doc = await section.createDocument();
        assertCurrent();
        const text = extractTextFromDocument(doc);
        if (text.length < 100) continue;
        const sectionChunks = chunkSection(
          doc,
          i,
          getChapterTitle(toc, i),
          bookHash,
          cumulativeSizes[i] ?? 0,
          pdfPageSections ? { pageNumber: i + 1 } : undefined,
        );
        aiLogger.chunker.section(i, text.length, sectionChunks.length);
        allChunks.push(...sectionChunks);
      } catch (e) {
        aiLogger.chunker.error(i, (e as Error).message);
      }
    }

    aiLogger.chunker.complete(bookHash, allChunks.length);

    if (allChunks.length === 0) {
      if (pdfPageSections) {
        throw new Error(
          _(
            'This PDF has no extractable text. It may be scanned; run OCR before indexing it for AI search.',
          ),
        );
      }
      aiLogger.rag.indexComplete(bookHash, 0, Date.now() - startTime);
      return;
    }

    onProgress?.({ current: 0, total: allChunks.length, phase: 'embedding' });
    aiLogger.embedding.start(embeddingModelName, allChunks.length);

    const texts = allChunks.map((c) => c.text);
    try {
      // Batched so each request stays well inside AI_TIMEOUTS.EMBEDDING_BATCH;
      // one POST per book times out on books with a few hundred chunks.
      const embeddings: number[][] = [];
      for (let start = 0; start < texts.length; start += EMBEDDING_BATCH_SIZE) {
        assertCurrent();
        const values = texts.slice(start, start + EMBEDDING_BATCH_SIZE);
        const { embeddings: batchEmbeddings } = await withRetryAndTimeout(
          () =>
            embedMany({
              model: provider.getEmbeddingModel(),
              values,
            }),
          AI_TIMEOUTS.EMBEDDING_BATCH,
          AI_RETRY_CONFIGS.EMBEDDING,
        );
        embeddings.push(...batchEmbeddings);
        onProgress?.({
          current: Math.min(start + values.length, texts.length),
          total: texts.length,
          phase: 'embedding',
        });
      }

      if (
        embeddings.length !== allChunks.length ||
        embeddings.some(
          (embedding) =>
            !Array.isArray(embedding) ||
            embedding.length === 0 ||
            embedding.some((value) => !Number.isFinite(value)),
        )
      ) {
        throw new Error('Embedding endpoint returned invalid vectors');
      }
      for (let i = 0; i < allChunks.length; i++) {
        allChunks[i]!.embedding = embeddings[i];
      }
      onProgress?.({ current: allChunks.length, total: allChunks.length, phase: 'embedding' });
      aiLogger.embedding.complete(embeddings.length, allChunks.length, embeddings[0]?.length || 0);
    } catch (e) {
      aiLogger.embedding.error('batch', (e as Error).message);
      if (!pdfPageSections) throw e;
      embeddingModelName = 'bm25-only';
    }

    assertCurrent();
    if (previousIndex) {
      await aiStore.clearBook(bookHash);
      assertCurrent();
    }
    onProgress?.({ current: 0, total: 2, phase: 'indexing' });
    aiLogger.store.saveChunks(bookHash, allChunks.length);
    await aiStore.saveChunks(allChunks, assertCurrent);

    onProgress?.({ current: 1, total: 2, phase: 'indexing' });
    aiLogger.store.saveBM25(bookHash);
    await aiStore.saveBM25Index(bookHash, allChunks, assertCurrent);

    const meta: BookIndexMeta = {
      bookHash,
      bookTitle: title,
      authorName: extractAuthor(bookDoc.metadata),
      totalSections: sections.length,
      totalChunks: allChunks.length,
      embeddingModel: embeddingModelName,
      pageNumberScheme: pdfPageSections ? 'pdf-section' : 'estimated',
      lastUpdated: Date.now(),
    };
    aiLogger.store.saveMeta(meta);
    await aiStore.saveMeta(meta, assertCurrent);

    onProgress?.({ current: 2, total: 2, phase: 'indexing' });
    aiLogger.rag.indexComplete(bookHash, allChunks.length, Date.now() - startTime);
  } catch (error) {
    aiLogger.rag.indexError(bookHash, (error as Error).message);
    throw error;
  }
}

export async function hybridSearch(
  bookHash: string,
  query: string,
  settings: AISettings,
  topK = 10,
  maxPage?: number,
): Promise<ScoredChunk[]> {
  aiLogger.search.query(query, maxPage);
  let queryEmbedding: number[] | null = null;
  const meta = await aiStore.getMeta(bookHash);
  if (!meta || meta.embeddingModel === embeddingIndexModelId(settings, true)) {
    const provider = getAIProvider(settings);
    try {
      // use AI SDK embed with provider's embedding model
      const { embedding } = await withRetryAndTimeout(
        () =>
          embed({
            model: provider.getEmbeddingModel(),
            value: query,
          }),
        AI_TIMEOUTS.EMBEDDING_SINGLE,
        AI_RETRY_CONFIGS.EMBEDDING,
      );
      queryEmbedding = embedding;
    } catch {
      // bm25 only fallback
    }
  }

  const results = await aiStore.hybridSearch(bookHash, queryEmbedding, query, topK, maxPage);
  aiLogger.search.hybridResults(results.length, [...new Set(results.map((r) => r.searchMethod))]);
  return results;
}

export async function clearBookIndex(bookHash: string): Promise<void> {
  aiLogger.store.clear(bookHash);
  await aiStore.clearBook(bookHash);
}
