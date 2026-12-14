import { useCallback, useEffect, useState } from 'react';
import { api, type Page } from './api';
import { UiIcon } from './UiIcon';

export function useRegister<T>(path: string, csrf: string, report: (error: unknown) => void) {
  const [query, setQuery] = useState('');
  const [offset, setOffset] = useState(0);
  const [page, setPage] = useState<Page<T> | null>(null);
  const [version, setVersion] = useState(0);
  const [failed, setFailed] = useState(false);
  const refresh = useCallback(() => setVersion(n => n + 1), []);

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    setFailed(false);
    setPage(null);
    const timer = setTimeout(() => {
      api<Page<T>>(`${path}?offset=${offset}&limit=25`, { method: 'POST', csrf, signal, body: { q: query } })
        .then(result => {
          if (signal.aborted) return;
          if (!result.items.length && offset) setOffset(0);
          else setPage(result);
        })
        .catch(error => { if (!signal.aborted) { setFailed(true); report(error); } });
    }, query ? 180 : 0);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [path, csrf, query, offset, version, report]);

  function search(text: string) { setQuery(text); setOffset(0); }
  return { page, query, search, setOffset, refresh, failed };
}

export function RegisterSearch({ label, placeholder, query, search }: {
  label: string; placeholder: string; query: string; search: (text: string) => void;
}) {
  return <div className="filters"><label className="search"><UiIcon name="search" />
    <input type="search" autoComplete="off" maxLength={254} aria-label={label} placeholder={placeholder}
      value={query} onChange={event => search(event.target.value)} />
  </label></div>;
}

export function PageNav({ page, go }: { page: Page<unknown>; go: (offset: number) => void }) {
  const { offset, total, limit } = page;
  if (!total) return null;
  return <div className="table-bottom">
    <span role="status">{offset + 1}–{offset + page.items.length} из {total}</span>
    {total > limit && <div className="row">
      <button className="btn" disabled={!offset} onClick={() => go(Math.max(offset - limit, 0))}>Назад</button>
      <button className="btn" disabled={offset + limit >= total} onClick={() => go(offset + limit)}>Далее</button>
    </div>}
  </div>;
}
