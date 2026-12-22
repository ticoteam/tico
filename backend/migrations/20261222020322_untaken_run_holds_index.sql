-- For finance/store/tico.py run_holds_settled: the settled run holds no entry has taken in yet, in id order. A hold stays
-- settled once an entry takes it in, so every other index reads all the holds ever settled for the few still waiting.
CREATE INDEX IF NOT EXISTS fin_holds_untaken ON fin_holds(id)
  WHERE source='run' AND status='settled' AND entry_id IS NULL;
