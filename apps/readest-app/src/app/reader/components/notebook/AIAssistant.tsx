'use client';

import { useState, useEffect, useCallback, useMemo, useRef } from 'react';
import {
  AssistantRuntimeProvider,
  useLocalRuntime,
  useAssistantRuntime,
  CompositeAttachmentAdapter,
  SimpleImageAttachmentAdapter,
  SimpleTextAttachmentAdapter,
  type ThreadMessage,
  type ThreadHistoryAdapter,
} from '@assistant-ui/react';

import { useTranslation } from '@/hooks/useTranslation';
import { useSettingsStore } from '@/store/settingsStore';
import { useBookDataStore } from '@/store/bookDataStore';
import { useReaderStore } from '@/store/readerStore';
import { useBookProgress } from '@/store/readerProgressStore';
import { useAIChatStore } from '@/store/aiChatStore';
import { useNotebookStore } from '@/store/notebookStore';
import { useNotebookDocumentStore } from '@/store/notebookDocumentStore';
import { aiLogger, createTauriAdapter, verifyEmbeddingModel } from '@/services/ai';
import { getAIProvider } from '@/services/ai/providers';
import {
  LegacyIdbBackend,
  ReedyBackend,
  ReedySourceStore,
  selectBackend,
  type RetrievalBackend,
  type SourceItem,
} from '@/services/ai/adapters';
import type { ComposerToggles } from '@/services/ai/adapters/TauriChatAdapter';
import type { EmbeddingProgress, AISettings, AIMessage } from '@/services/ai/types';
import type { RetrievedChunk } from '@/services/reedy/retrieval/BookRetriever';
import { useEnv } from '@/context/EnvContext';
import { useAuth } from '@/context/AuthContext';
import { aiAccountScope, aiUserScope } from '@/services/ai/accountScope';
import { isTauriAppPlatform } from '@/services/environment';
import type { AppService } from '@/types/system';
import { ReedyAssistant } from '@/services/reedy/ui/ReedyAssistant';
import { useReedyStore } from '@/services/reedy/store/reedyStore';
import type { ReadingContextSnapshot } from '@/services/reedy/tools/builtins/types';
import type { BookNote } from '@/types/book';

import { Button } from '@/components/ui/button';
import { Loader2Icon, BookOpenIcon } from 'lucide-react';
import { Thread } from '@/components/assistant/Thread';
import ConfirmDialog from '@/components/ConfirmDialog';

const DEFAULT_TOGGLES: ComposerToggles = { webSearch: false, includeNotes: true, thinking: false };
const TOGGLES_STORAGE_KEY = 'readest_ai_composer_toggles';

function loadToggles(): ComposerToggles {
  try {
    const saved = JSON.parse(
      localStorage.getItem(TOGGLES_STORAGE_KEY) ?? '{}',
    ) as Partial<ComposerToggles>;
    return { ...DEFAULT_TOGGLES, ...saved };
  } catch {
    return DEFAULT_TOGGLES;
  }
}

// Helper function to convert AIMessage array to ExportedMessageRepository format
// Each message needs to be wrapped with { message, parentId } structure
function convertToExportedMessages(
  aiMessages: AIMessage[],
): { message: ThreadMessage; parentId: string | null }[] {
  return aiMessages.map((msg, idx) => {
    const baseMessage = {
      id: msg.id,
      content: [{ type: 'text' as const, text: msg.content }],
      createdAt: new Date(msg.createdAt),
      metadata: { custom: {} },
    };

    // Build role-specific message to satisfy ThreadMessage union type
    const threadMessage: ThreadMessage =
      msg.role === 'user'
        ? ({
            ...baseMessage,
            role: 'user' as const,
            attachments: [] as const,
          } as unknown as ThreadMessage)
        : ({
            ...baseMessage,
            role: 'assistant' as const,
            status: { type: 'complete' as const, reason: 'stop' as const },
          } as unknown as ThreadMessage);

    return {
      message: threadMessage,
      parentId: idx > 0 ? (aiMessages[idx - 1]?.id ?? null) : null,
    };
  });
}

interface AIAssistantProps {
  bookKey: string;
}

// inner component that uses the runtime hook
const AIAssistantChat = ({
  aiSettings,
  bookHash,
  bookTitle,
  authorName,
  currentPage,
  currentSectionIndex,
  backend,
  sourceStore,
  currentTurnId,
  setCurrentTurnId,
  isPdf,
  onSourceClick,
  onResetIndex,
  getAnnotationsContext,
}: {
  aiSettings: AISettings;
  bookHash: string;
  bookTitle: string;
  authorName: string;
  currentPage: number;
  currentSectionIndex: number;
  backend: RetrievalBackend;
  sourceStore: ReedySourceStore;
  currentTurnId: string | null;
  setCurrentTurnId: (id: string | null) => void;
  isPdf: boolean;
  onSourceClick?: (source: SourceItem) => void;
  onResetIndex: () => void;
  getAnnotationsContext?: () => string;
}) => {
  const {
    activeConversationId,
    messages: storedMessages,
    addMessage,
    isLoadingHistory,
  } = useAIChatStore();
  const currentTurnIdRef = useRef<string | null>(null);
  const handleTurnStart = useCallback(
    (id: string) => {
      currentTurnIdRef.current = id;
      setCurrentTurnId(id);
    },
    [setCurrentTurnId],
  );

  const [toggles, setToggles] = useState<ComposerToggles>(loadToggles);
  const handleToggle = useCallback((key: keyof ComposerToggles) => {
    setToggles((prev) => {
      const next = { ...prev, [key]: !prev[key] };
      try {
        localStorage.setItem(TOGGLES_STORAGE_KEY, JSON.stringify(next));
      } catch {
        /* storage unavailable */
      }
      return next;
    });
  }, []);

  useEffect(() => {
    currentTurnIdRef.current = null;
    setCurrentTurnId(null);
  }, [activeConversationId, setCurrentTurnId]);

  // use a ref to keep up-to-date options without triggering re-renders of the runtime
  const optionsRef = useRef({
    settings: aiSettings,
    bookHash,
    bookTitle,
    authorName,
    currentPage,
    currentSectionIndex,
    isPdf,
    backend,
    sourceStore,
    onTurnStart: handleTurnStart,
    composerToggles: toggles,
    getNotebookContext: (): string => '',
    getAnnotationsContext,
  });

  // update ref on every render with latest values
  useEffect(() => {
    optionsRef.current = {
      settings: aiSettings,
      bookHash,
      bookTitle,
      authorName,
      currentPage,
      currentSectionIndex,
      isPdf,
      backend,
      sourceStore,
      onTurnStart: handleTurnStart,
      composerToggles: toggles,
      getNotebookContext: () =>
        useNotebookDocumentStore.getState().sessions[bookHash]?.content ?? '',
      getAnnotationsContext,
    };
  });

  // create adapter ONCE and keep it stable
  const adapter = useMemo(() => {
    // eslint-disable-next-line react-hooks/refs -- intentional: we read optionsRef inside a deferred callback, not during render
    return createTauriAdapter(() => optionsRef.current);
  }, []);

  // Create history adapter to load/persist messages
  const historyAdapter = useMemo<ThreadHistoryAdapter | undefined>(() => {
    if (!activeConversationId) return undefined;

    return {
      async load() {
        // storedMessages are already loaded by aiChatStore when conversation is selected
        return {
          messages: convertToExportedMessages(storedMessages),
        };
      },
      async append(item) {
        // item is ExportedMessageRepositoryItem - access the actual message via .message
        const msg = item.message;
        // Persist new messages to our store
        if (activeConversationId && msg.role !== 'system') {
          const textContent = msg.content
            .filter(
              (part): part is { type: 'text'; text: string } =>
                'type' in part && part.type === 'text',
            )
            .map((part) => part.text)
            .join('\n');

          if (textContent) {
            await addMessage({
              id: msg.id,
              conversationId: activeConversationId,
              role: msg.role as 'user' | 'assistant',
              content: textContent,
              sources:
                msg.role === 'assistant' && currentTurnIdRef.current
                  ? sourceStore.get(currentTurnIdRef.current)
                  : undefined,
            });
          }
        }
      },
    };
  }, [activeConversationId, storedMessages, addMessage, sourceStore]);

  const sourcesByMessageId = useMemo(
    () =>
      Object.fromEntries(
        storedMessages
          .filter((message) => message.sources?.length)
          .map((message) => [message.id, message.sources!]),
      ),
    [storedMessages],
  );

  return (
    <AIAssistantWithRuntime
      scope={bookHash}
      adapter={adapter}
      historyAdapter={historyAdapter}
      onResetIndex={onResetIndex}
      isLoadingHistory={isLoadingHistory}
      hasActiveConversation={!!activeConversationId}
      sourceStore={sourceStore}
      currentTurnId={currentTurnId}
      sourcesByMessageId={sourcesByMessageId}
      isPdf={isPdf}
      onSourceClick={onSourceClick}
      toggles={toggles}
      onToggle={handleToggle}
    />
  );
};

const AIAssistantWithRuntime = ({
  scope,
  adapter,
  historyAdapter,
  onResetIndex,
  isLoadingHistory,
  hasActiveConversation,
  sourceStore,
  currentTurnId,
  sourcesByMessageId,
  isPdf,
  onSourceClick,
  toggles,
  onToggle,
}: {
  scope: string;
  adapter: NonNullable<ReturnType<typeof createTauriAdapter>>;
  historyAdapter?: ThreadHistoryAdapter;
  onResetIndex: () => void;
  isLoadingHistory: boolean;
  hasActiveConversation: boolean;
  sourceStore: ReedySourceStore;
  currentTurnId: string | null;
  sourcesByMessageId: Record<string, SourceItem[]>;
  isPdf: boolean;
  onSourceClick?: (source: SourceItem) => void;
  toggles: ComposerToggles;
  onToggle: (key: keyof ComposerToggles) => void;
}) => {
  const attachmentsAdapter = useMemo(
    () =>
      new CompositeAttachmentAdapter([
        new SimpleImageAttachmentAdapter(),
        new SimpleTextAttachmentAdapter(),
      ]),
    [],
  );
  const runtime = useLocalRuntime(adapter, {
    adapters: {
      history: historyAdapter,
      attachments: attachmentsAdapter,
    },
  });

  if (!runtime) return null;

  return (
    <AssistantRuntimeProvider runtime={runtime}>
      <ThreadWrapper
        scope={scope}
        onResetIndex={onResetIndex}
        isLoadingHistory={isLoadingHistory}
        hasActiveConversation={hasActiveConversation}
        sourceStore={sourceStore}
        currentTurnId={currentTurnId}
        sourcesByMessageId={sourcesByMessageId}
        isPdf={isPdf}
        onSourceClick={onSourceClick}
        toggles={toggles}
        onToggle={onToggle}
      />
    </AssistantRuntimeProvider>
  );
};

const ThreadWrapper = ({
  scope,
  onResetIndex,
  isLoadingHistory,
  hasActiveConversation,
  sourceStore,
  currentTurnId,
  sourcesByMessageId,
  isPdf,
  onSourceClick,
  toggles,
  onToggle,
}: {
  scope: string;
  onResetIndex: () => void;
  isLoadingHistory: boolean;
  hasActiveConversation: boolean;
  sourceStore: ReedySourceStore;
  currentTurnId: string | null;
  sourcesByMessageId: Record<string, SourceItem[]>;
  isPdf: boolean;
  onSourceClick?: (source: SourceItem) => void;
  toggles: ComposerToggles;
  onToggle: (key: keyof ComposerToggles) => void;
}) => {
  const [sources, setSources] = useState<RetrievedChunk[]>(
    currentTurnId ? sourceStore.get(currentTurnId) : [],
  );
  const assistantRuntime = useAssistantRuntime();
  const pendingPrompt = useNotebookStore((state) => state.aiSelectionPrompt);
  const setAiSelectionPrompt = useNotebookStore((state) => state.setAiSelectionPrompt);
  const { setActiveConversation } = useAIChatStore();

  useEffect(() => {
    if (!pendingPrompt || pendingPrompt.scope !== scope) return;
    assistantRuntime.thread.composer.setText(pendingPrompt.text);
    setAiSelectionPrompt(null);
  }, [assistantRuntime, pendingPrompt, scope, setAiSelectionPrompt]);

  // Subscribe to the active turn's slot in the source store. Replaces the
  // pre-Reedy 500ms poll over a module-global lastSources (per plan §M1.7).
  useEffect(() => {
    if (!currentTurnId) {
      setSources([]);
      return;
    }
    setSources(sourceStore.get(currentTurnId));
    return sourceStore.subscribe(currentTurnId, setSources);
  }, [currentTurnId, sourceStore]);

  const handleClear = useCallback(() => {
    sourceStore.clear();
    setSources([]);
    setActiveConversation(null);
    assistantRuntime.switchToNewThread();
  }, [assistantRuntime, setActiveConversation, sourceStore]);

  return (
    <Thread
      sources={sources}
      sourcesByMessageId={sourcesByMessageId}
      isPdf={isPdf}
      onSourceClick={onSourceClick}
      onClear={handleClear}
      onResetIndex={onResetIndex}
      isLoadingHistory={isLoadingHistory}
      hasActiveConversation={hasActiveConversation}
      toggles={toggles}
      onToggle={onToggle}
    />
  );
};

/**
 * Phase 4.3 router. Switches between the legacy / Reedy-MVP path
 * (LegacyAIAssistant) and the Phase 4 agent-runtime path
 * (ReedyAgentAssistantBridge) based on aiSettings.reedy.runtime.
 *
 * The split is at component boundary rather than inside one component
 * so hooks always run in stable order on whichever path is rendered.
 */
const AIAssistant = ({ bookKey }: AIAssistantProps) => {
  const { appService } = useEnv();
  const { user } = useAuth();
  const { settings } = useSettingsStore();
  const scopedBookHash = aiAccountScope(bookKey.split('-')[0] || '', user?.id);
  const activeScope = useAIChatStore((state) => state.currentBookHash);
  const activeReedyScope = useReedyStore((state) => state.scope);
  const loadConversations = useAIChatStore((state) => state.loadConversations);
  useEffect(() => {
    const pending = useNotebookStore.getState().aiSelectionPrompt;
    if (pending && pending.scope !== scopedBookHash) {
      useNotebookStore.getState().setAiSelectionPrompt(null);
    }
    useReedyStore.getState().activateScope(scopedBookHash);
    void loadConversations(scopedBookHash);
  }, [loadConversations, scopedBookHash]);
  const getBookData = useBookDataStore((s) => s.getBookData);
  const bookData = getBookData(bookKey);

  const reedyRuntime = settings?.aiSettings?.reedy?.runtime ?? 'mvp';
  const useAgentRuntime =
    settings?.aiSettings?.enabled === true &&
    settings?.aiSettings?.reedy?.enabled === true &&
    reedyRuntime === 'agent' &&
    !!appService &&
    isTauriAppPlatform() &&
    !!bookData?.bookDoc;

  // A scope change must clear shared chat state before any previous messages render.
  if (activeScope !== scopedBookHash || activeReedyScope !== scopedBookHash) return null;
  if (useAgentRuntime) return <ReedyAgentAssistantBridge key={scopedBookHash} bookKey={bookKey} />;
  return <LegacyAIAssistant key={scopedBookHash} bookKey={bookKey} />;
};

const LegacyAIAssistant = ({ bookKey }: AIAssistantProps) => {
  const _ = useTranslation();
  const { appService } = useEnv();
  const { settings } = useSettingsStore();
  const getBookData = useBookDataStore((s) => s.getBookData);
  const getView = useReaderStore((s) => s.getView);
  const bookData = getBookData(bookKey);
  // Reactive: chat context follows the user's current reading position.
  const progress = useBookProgress(bookKey);

  const [isLoading, setIsLoading] = useState(true);
  const [isIndexing, setIsIndexing] = useState(false);
  const [indexProgress, setIndexProgress] = useState<EmbeddingProgress | null>(null);
  const [indexError, setIndexError] = useState<string | null>(null);
  const [indexed, setIndexed] = useState(false);
  const [currentTurnId, setCurrentTurnId] = useState<string | null>(null);
  const [confirmReset, setConfirmReset] = useState(false);
  const [resetBusy, setResetBusy] = useState(false);
  const [resetError, setResetError] = useState<string | null>(null);

  const { user } = useAuth();
  const bookHash = aiAccountScope(bookKey.split('-')[0] || '', user?.id);
  const bookTitle = bookData?.book?.title || 'Unknown';
  const authorName = bookData?.book?.author || '';
  const currentPage = progress?.pageinfo?.current ?? 0;
  const currentSectionIndex = progress?.section?.current ?? 0;
  const aiSettings = settings?.aiSettings;

  const getAnnotationsContext = useCallback(() => {
    const data = useBookDataStore.getState().getBookData(bookKey);
    const notes = (data?.config?.booknotes ?? []) as BookNote[];
    return notes
      .map((n) => (n.text || n.note ? `「${n.text ?? ''}」 → ${n.note ?? ''}` : ''))
      .filter(Boolean)
      .join('\n');
  }, [bookKey]);

  // Per-instance source store, plus the active backend chosen via the same
  // selectBackend gate the chat adapter will hit (Reedy on Tauri when
  // enabled; legacy IDB otherwise).
  const sourceStore = useMemo(() => new ReedySourceStore(), []);
  const backend = useMemo<RetrievalBackend | null>(() => {
    if (!aiSettings) return null;
    const legacy = new LegacyIdbBackend(aiSettings, bookData?.book?.format === 'PDF');
    const reedy: RetrievalBackend | null =
      appService && isTauriAppPlatform()
        ? new ReedyBackend(appService as AppService, aiSettings)
        : null;
    return selectBackend({ settings: aiSettings, isTauri: isTauriAppPlatform(), legacy, reedy });
  }, [aiSettings, appService, bookData?.book?.format]);

  // check if book is indexed on mount
  useEffect(() => {
    if (bookHash && backend) {
      backend.isIndexed(bookHash).then((result) => {
        setIndexed(result);
        setIsLoading(false);
      });
    } else if (!backend) {
      setIsLoading(false);
    } else {
      setIsLoading(false);
    }
  }, [bookHash, backend]);

  const handleIndex = useCallback(async () => {
    if (!bookData?.bookDoc || !aiSettings || !backend) return;
    setIndexError(null);
    setIsIndexing(true);
    try {
      // Indexing uses an embedding model even when Reedy is disabled. Probe it
      // first so a chat-only endpoint produces an actionable setting error.
      await verifyEmbeddingModel(getAIProvider(aiSettings));
      await backend.indexBook(bookData.bookDoc, bookHash, { onProgress: setIndexProgress });
      setIndexed(true);
    } catch (e) {
      const message = e instanceof Error ? e.message : String(e);
      aiLogger.rag.indexError(bookHash, message);
      setIndexError(_(message));
    } finally {
      setIsIndexing(false);
      setIndexProgress(null);
    }
  }, [bookData?.bookDoc, bookHash, aiSettings, backend]);

  const handleResetIndex = useCallback(() => {
    setResetError(null);
    setConfirmReset(true);
  }, []);

  const handleConfirmReset = useCallback(async () => {
    if (!backend) return;
    setResetBusy(true);
    setResetError(null);
    try {
      await backend.clearBook(bookHash);
      setIndexed(false);
      setConfirmReset(false);
    } catch (cause) {
      setResetError(
        cause instanceof Error
          ? _(cause.message)
          : _('Could not re-index the book. Please try again.'),
      );
    } finally {
      setResetBusy(false);
    }
  }, [backend, bookHash, _]);

  // PDF sections map one-to-one to pages, including for legacy chunks without CFI.
  const handleSourceClick = useCallback(
    (source: SourceItem) => {
      const target = source.cfi || (bookData?.book?.format === 'PDF' ? source.sectionIndex : null);
      if (target === null) return;
      getView(bookKey)?.goTo(target);
    },
    [bookKey, bookData?.book?.format, getView],
  );

  if (!aiSettings?.enabled) {
    return (
      <div className='flex h-full items-center justify-center p-4'>
        <p className='text-muted-foreground text-sm'>{_('Enable AI in Settings')}</p>
      </div>
    );
  }

  // show nothing while checking index status to prevent flicker
  if (isLoading) {
    return null;
  }

  const progressPercent =
    indexProgress?.phase === 'embedding' && indexProgress.total > 0
      ? Math.round((indexProgress.current / indexProgress.total) * 100)
      : 0;

  if (!indexed && !isIndexing) {
    return (
      <div className='flex h-full flex-col items-center justify-center gap-3 p-4 text-center'>
        <div className='bg-primary/10 rounded-full p-3'>
          <BookOpenIcon className='text-primary size-6' />
        </div>
        <div>
          <h3 className='text-foreground mb-0.5 text-sm font-medium'>{_('Index This Book')}</h3>
          <p className='text-muted-foreground text-xs'>
            {_('Enable AI search and chat for this book')}
          </p>
          <p className='text-muted-foreground max-w-md text-xs'>
            {_(
              'Book chat needs an embedding model. Configure it and run Test Connection in Settings > AI Assistant before indexing.',
            )}
          </p>
        </div>
        <Button onClick={handleIndex} size='sm' className='h-8 text-xs'>
          <BookOpenIcon className='mr-1.5 size-3.5' />
          {_('Start Indexing')}
        </Button>
        {indexError && (
          <p role='alert' className='text-error max-w-md text-xs'>
            {indexError}
          </p>
        )}
      </div>
    );
  }

  if (isIndexing) {
    return (
      <div className='flex h-full flex-col items-center justify-center gap-3 p-4 text-center'>
        <Loader2Icon className='text-primary size-6 animate-spin' />
        <div>
          <p className='text-foreground mb-1 text-sm font-medium'>{_('Indexing book...')}</p>
          <p className='text-muted-foreground text-xs'>
            {indexProgress?.phase === 'embedding'
              ? `${indexProgress.current} / ${indexProgress.total} chunks`
              : _('Preparing...')}
          </p>
        </div>
        <div className='bg-muted h-1.5 w-32 overflow-hidden rounded-full'>
          <div
            className='bg-primary h-full transition-all duration-300'
            style={{ width: `${progressPercent}%` }}
          />
        </div>
      </div>
    );
  }

  if (!backend) return null;

  return (
    <>
      <AIAssistantChat
        aiSettings={aiSettings}
        bookHash={bookHash}
        bookTitle={bookTitle}
        authorName={authorName}
        currentPage={currentPage}
        currentSectionIndex={currentSectionIndex}
        backend={backend}
        sourceStore={sourceStore}
        currentTurnId={currentTurnId}
        setCurrentTurnId={setCurrentTurnId}
        isPdf={bookData?.book?.format === 'PDF'}
        onSourceClick={handleSourceClick}
        onResetIndex={handleResetIndex}
        getAnnotationsContext={getAnnotationsContext}
      />
      {confirmReset && (
        <ConfirmDialog
          title={_('Are you sure you want to re-index this book?')}
          message={_('Re-indexing clears the current index and indexes the book again.')}
          confirmLabel={_('Re-index')}
          cancelLabel={_('Cancel')}
          busy={resetBusy}
          error={resetError ?? undefined}
          onConfirm={() => void handleConfirmReset()}
          onCancel={() => setConfirmReset(false)}
        />
      )}
    </>
  );
};

/**
 * Bridge from the notebook AI tab into the Phase 4 ReedyAssistant.
 *
 * Kept separate from AIAssistant so legacy props/state don't leak in
 * and we don't pay the cost of constructing the agent runtime when the
 * user is on the MVP path. The flag check in AIAssistant guarantees this
 * only renders when aiSettings.reedy.runtime === 'agent'.
 */
const ReedyAgentAssistantBridge = ({ bookKey }: AIAssistantProps) => {
  const { appService } = useEnv();
  const { settings } = useSettingsStore();
  const getBookData = useBookDataStore((s) => s.getBookData);
  const getView = useReaderStore((s) => s.getView);
  const bookData = getBookData(bookKey);
  // Reactive: agent runtime needs the latest reading position to seed
  // tool calls.
  const progress = useBookProgress(bookKey);

  const { user } = useAuth();
  const bookHash = aiAccountScope(bookKey.split('-')[0] || '', user?.id);
  const aiSettings = settings?.aiSettings;

  const readingContext = useMemo<ReadingContextSnapshot>(
    () => ({
      cfi: progress?.location ?? null,
      sectionIndex: progress?.section?.current ?? 0,
      chapterTitle: progress?.sectionLabel ?? null,
      pageNumber: progress?.pageinfo?.current ?? 0,
    }),
    [progress],
  );

  const handleNavigate = useCallback(
    (cfi: string) => {
      getView(bookKey)?.goTo(cfi);
    },
    [bookKey, getView],
  );

  if (!aiSettings || !appService || !bookData?.bookDoc) return null;

  return (
    <ReedyAssistant
      key={bookHash}
      appService={appService as AppService}
      bookDoc={bookData.bookDoc}
      bookHash={bookHash}
      bookKey={bookKey}
      userId={aiUserScope(user?.id)}
      aiSettings={aiSettings}
      readingContext={readingContext}
      onNavigateToCfi={handleNavigate}
    />
  );
};

export default AIAssistant;
