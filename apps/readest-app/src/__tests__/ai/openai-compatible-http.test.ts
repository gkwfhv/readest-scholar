/** @vitest-environment jsdom */
import { createServer, type Server } from 'node:http';
import { AddressInfo } from 'node:net';
import { afterAll, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { embed, generateText } from 'ai';
import { DEFAULT_AI_SETTINGS } from '@/services/ai/constants';
import { verifyEmbeddingModel } from '@/services/ai/embeddingPreflight';
import {
  fetchOpenRouterModels,
  OpenRouterProvider,
} from '@/services/ai/providers/OpenRouterProvider';

const session = vi.hoisted(() => ({ scholar: false, apiBase: '', token: 'sync-session-token' }));
vi.mock('@/services/environment', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/services/environment')>()),
  isScholarReleaseBundle: () => session.scholar,
  getAPIBaseUrl: () => session.apiBase,
}));
vi.mock('@/services/runtimeConfig', () => ({
  getRuntimeConfig: () => ({ selfHosted: session.scholar, apiBaseUrl: session.apiBase }),
}));
vi.mock('@/utils/access', () => ({ getAccessToken: async () => session.token }));

interface RequestRecord {
  path: string;
  authorization: string | undefined;
  model: string | undefined;
}
const records: RequestRecord[] = [];
const scholarVector = Array.from({ length: 1024 }, () => 0.25);
let server: Server;
let baseUrl: string;

beforeAll(async () => {
  server = createServer(async (request, response) => {
    const chunks: Buffer[] = [];
    for await (const chunk of request) chunks.push(Buffer.from(chunk));
    const body = chunks.length
      ? (JSON.parse(Buffer.concat(chunks).toString()) as { model?: string })
      : {};
    records.push({
      path: request.url ?? '',
      authorization: request.headers.authorization,
      model: body.model,
    });
    response.setHeader('Content-Type', 'application/json');
    if (request.url === '/v1/models') {
      response.end(JSON.stringify({ data: [{ id: 'custom-chat' }, { id: 'custom-embed' }] }));
    } else if (request.url === '/api/scholar/ai/embeddings') {
      response.end(JSON.stringify({ embeddings: [scholarVector] }));
    } else if (request.url === '/v1/embeddings' || request.url === '/custom/v1/embeddings') {
      response.end(
        JSON.stringify({
          object: 'list',
          data: [{ object: 'embedding', index: 0, embedding: [0.5, 0.5] }],
          model: 'custom-embed',
          usage: { prompt_tokens: 2, total_tokens: 2 },
        }),
      );
    } else if (request.url === '/v1/chat/completions') {
      response.end(
        JSON.stringify({
          id: 'chatcmpl-local-probe',
          object: 'chat.completion',
          created: 1,
          model: 'custom-chat',
          choices: [
            {
              index: 0,
              message: { role: 'assistant', content: 'local compatible response' },
              finish_reason: 'stop',
            },
          ],
          usage: { prompt_tokens: 2, completion_tokens: 3, total_tokens: 5 },
        }),
      );
    } else {
      response.statusCode = 404;
      response.end('{}');
    }
  });
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  baseUrl = `http://127.0.0.1:${(server.address() as AddressInfo).port}/v1`;
});

afterAll(async () => {
  await new Promise<void>((resolve, reject) =>
    server.close((error) => (error ? reject(error) : resolve())),
  );
});

describe('OpenAI-compatible HTTP integration', () => {
  beforeEach(() => {
    records.length = 0;
    session.scholar = false;
  });

  it('uses configured model IDs and bearer key for models, embeddings and chat', async () => {
    const provider = new OpenRouterProvider({
      ...DEFAULT_AI_SETTINGS,
      provider: 'openrouter',
      openrouterBaseUrl: baseUrl,
      openrouterApiKey: 'synthetic-test-key',
      openrouterModel: 'custom-chat',
      openrouterEmbeddingModel: 'custom-embed',
    });
    expect(
      (await fetchOpenRouterModels(baseUrl, 'synthetic-test-key')).map((model) => model.id),
    ).toEqual(['custom-chat', 'custom-embed']);
    expect(await provider.healthCheck()).toBe(true);
    expect(
      (await embed({ model: provider.getEmbeddingModel(), value: 'sample text' })).embedding,
    ).toEqual([0.5, 0.5]);
    expect((await generateText({ model: provider.getModel(), prompt: 'hello' })).text).toBe(
      'local compatible response',
    );
    expect(records.map((record) => record.path)).toEqual([
      '/v1/models',
      '/v1/models',
      '/v1/embeddings',
      '/v1/chat/completions',
    ]);
    expect(records.every((record) => record.authorization === 'Bearer synthetic-test-key')).toBe(
      true,
    );
    expect(records.filter((record) => record.model).map((record) => record.model)).toEqual([
      'custom-embed',
      'custom-chat',
    ]);
  });

  it('checks the default embedding model through the configured Base URL when left blank', async () => {
    const provider = new OpenRouterProvider({
      ...DEFAULT_AI_SETTINGS,
      provider: 'openrouter',
      openrouterBaseUrl: baseUrl,
      openrouterApiKey: 'synthetic-test-key',
    });

    await verifyEmbeddingModel(provider);

    expect(records).toEqual([
      {
        path: '/v1/embeddings',
        authorization: 'Bearer synthetic-test-key',
        model: 'openai/text-embedding-3-small',
      },
    ]);
  });

  it('uses the configured Scholar synchronization API and session with blank embedding settings', async () => {
    session.scholar = true;
    session.apiBase = baseUrl.replace('/v1', '/api');
    const provider = new OpenRouterProvider({
      ...DEFAULT_AI_SETTINGS,
      provider: 'openrouter',
      openrouterBaseUrl: baseUrl,
      openrouterApiKey: 'synthetic-chat-key',
    });
    expect(
      (await embed({ model: provider.getEmbeddingModel(), value: 'document' })).embedding,
    ).toEqual(scholarVector);
    expect(records).toEqual([
      { path: '/api/scholar/ai/embeddings', authorization: 'Bearer sync-session-token' },
    ]);
  });

  it('sends only the dedicated key to the independently configured embedding endpoint', async () => {
    const settings = {
      ...DEFAULT_AI_SETTINGS,
      provider: 'openrouter' as const,
      openrouterBaseUrl: baseUrl,
      openrouterApiKey: 'synthetic-chat-key',
      openrouterEmbeddingBaseUrl: baseUrl.replace('/v1', '/custom/v1'),
      openrouterEmbeddingModel: 'custom-embed',
    };
    await verifyEmbeddingModel(
      new OpenRouterProvider({ ...settings, openrouterEmbeddingApiKey: 'embedding-key' }),
    );
    await verifyEmbeddingModel(new OpenRouterProvider(settings));

    expect(records.map(({ path, authorization }) => [path, authorization])).toEqual([
      ['/custom/v1/embeddings', 'Bearer embedding-key'],
      ['/custom/v1/embeddings', undefined],
    ]);
  });
});
