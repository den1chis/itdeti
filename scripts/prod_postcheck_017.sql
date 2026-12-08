-- prod_postcheck_017.sql — проверка прод-базы ПОСЛЕ миграции 017_calendar_feed.sql (ссылка подписки на календарь).
-- ТОЛЬКО ЧТЕНИЕ. Запуск: python scripts/prod_ops.py --prod postcheck 017
-- Формат и правила — как в prod_preflight.sql. Не норма — СТОП, код не выкладывать
-- (старый код новую таблицу не замечает: миграция только добавляет).

-- [1] Новая таблица на месте.
-- @expect all_true
SELECT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = 'public' AND table_name = 'calendar_feed_tokens') AS calendar_feed_tokens;

-- [2] RLS у новой таблицы включён.
-- @expect scalar == 1
SELECT count(*) AS with_rls
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relkind = 'r' AND c.relrowsecurity AND c.relname = 'calendar_feed_tokens';

-- [3] Колонки, которые читает и пишет новый код.
-- @expect scalar == 6
SELECT count(*) AS columns
FROM information_schema.columns
WHERE table_schema = 'public' AND table_name = 'calendar_feed_tokens'
  AND column_name IN ('id', 'user_id', 'token_hash', 'created_at', 'revoked_at', 'last_used_at');

-- [4] Индексы 017 созданы и действительны (по user_id и «одна живая ссылка на пользователя»).
-- @expect scalar == 2
SELECT count(*) AS valid_indexes
FROM pg_index i
JOIN pg_class c ON c.oid = i.indexrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND i.indisvalid
  AND c.relname IN ('idx_calendar_feed_tokens_user_id', 'uq_calendar_feed_tokens_live');

-- [5] Новая таблица пустая (ссылку владелец получит сам в CRM).
-- @expect scalar == 0
SELECT count(*) AS rows_in_new_table FROM public.calendar_feed_tokens;
