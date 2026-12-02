BEGIN;

ALTER TABLE public.scholar_ai_credentials
  DROP CONSTRAINT scholar_ai_credentials_kind_check,
  ADD CONSTRAINT scholar_ai_credentials_kind_check
    CHECK (kind IN ('aiGatewayApiKey', 'openrouterApiKey', 'openrouterEmbeddingApiKey'));

NOTIFY pgrst, 'reload schema';
COMMIT;
