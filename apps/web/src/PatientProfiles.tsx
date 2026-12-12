import { useEffect, useState } from 'react';
import { api, errorText, type Doctor, type Page, type ServerStudy } from './api';
import { doctorName } from './PatientFields';
import { TaskDialog } from './TaskDialog';
import { UiIcon, initials } from './UiIcon';

export type PatientRecord = {
  id: string;
  local_identifier: string;
  display_name: string;
  birth_date: string | null;
};

export type PatientDetails = PatientRecord & {
  phone: string | null;
  referring_doctor_id: string | null;
  referring_clinic_id: string | null;
};

export function Identity({ patient }: { patient: PatientRecord }) {
  return <div className="patient-cell profile-identity">
    <span className="avatar" aria-hidden="true">{initials(patient.display_name)}</span>
    <div><strong>{patient.display_name}</strong>
      <small>{patient.birth_date ? patient.birth_date.split('-').reverse().join('.') : 'Дата рождения не указана'} · {patient.local_identifier}</small>
    </div>
  </div>;
}

function Results<T extends { id: string }>({ path, empty, render, query, csrf }: {
  path: string; query?: string; csrf?: string; empty: string; render: (item: T) => React.ReactNode;
}) {
  const [offset, setOffset] = useState(0);
  const [page, setPage] = useState<Page<T> | null>(null);
  const [error, setError] = useState('');
  useEffect(() => {
    const controller = new AbortController();
    const timer = setTimeout(() => {
      const separator = path.includes('?') ? '&' : '?';
      api<Page<T>>(`${path}${separator}limit=10&offset=${offset}`, {
        signal: controller.signal,
        ...(query === undefined ? {} : { method: 'POST', body: { q: query }, csrf }),
      })
        .then(data => { if (!controller.signal.aborted) setPage(data); })
        .catch(e => { if (!controller.signal.aborted) setError(errorText(e)); });
    }, 150);
    return () => { controller.abort(); clearTimeout(timer); };
  }, [path, offset, query, csrf]);
  function go(to: number) { setPage(null); setOffset(to); }
  if (error) return <p className="error" role="alert">{error}</p>;
  if (!page) return <p className="task-context" role="status">Загрузка…</p>;
  if (!page.total) return <p className="task-context">{empty}</p>;
  return <>
    <ul className="profile-results">{page.items.map(item => <li key={item.id}>{render(item)}</li>)}</ul>
    {page.total > page.limit && <div className="workbench-actions">
      <button className="btn" disabled={!offset} onClick={() => go(offset - page.limit)}>Назад</button>
      <button className="btn" disabled={offset + page.limit >= page.total} onClick={() => go(offset + page.limit)}>Далее</button>
    </div>}
  </>;
}

export function PatientDirectory({ choose, create, close, csrf }: {
  csrf: string;
  choose: (p: PatientDetails) => void; create: () => void; close: () => void;
}) {
  const [query, setQuery] = useState('');
  const [selection, setSelection] = useState<PatientRecord | null>(null);
  const [error, setError] = useState('');
  useEffect(() => {
    if (!selection) return;
    const controller = new AbortController();
    api<PatientDetails>(`/staff/patients/${selection.id}`, { signal: controller.signal })
      .then(profile => { if (!controller.signal.aborted) choose(profile); })
      .catch(e => { if (!controller.signal.aborted) { setError(errorText(e)); setSelection(null); } });
    return () => controller.abort();
  }, [selection, choose]);
  return <TaskDialog title="Пациенты" onClose={close}>
    <section className="panel panel-pad task-panel">
      <h2>Пациенты</h2>
      <div className="stack task-form">
        <label className="search"><UiIcon name="search" />
          <input type="search" aria-label="Поиск по ФИО или номеру анкеты" placeholder="Поиск по ФИО или номеру анкеты"
            value={query} autoComplete="off" maxLength={160} onChange={event => { setSelection(null); setError(''); setQuery(event.target.value); }} />
        </label>
        <Results<PatientRecord> key={query} path="/staff/patients/search" query={query} csrf={csrf}
          empty={query ? 'Пациенты не найдены.' : 'Пока нет анкет.'}
          render={patient => <button onClick={() => { setError(''); setSelection(patient); }}>
            <Identity patient={patient} /><UiIcon name="open" />
          </button>} />
        {error && <p className="error" role="alert">{error}</p>}
        <button className="btn" type="button" onClick={create}><UiIcon name="plus" />Новый пациент</button>
      </div>
    </section>
  </TaskDialog>;
}

export function PatientProfile({ patient, add, edit, referral, open, back, close, states }: {
  edit: () => void; referral?: Doctor;
  patient: PatientDetails; add: () => void; open: (s: ServerStudy) => void;
  back: () => void; close: () => void; states: Record<string, string>;
}) {
  return <TaskDialog title="Анкета пациента" onClose={close}>
    <section className="panel panel-pad task-panel">
      <h2>Анкета пациента</h2>
      <Identity patient={patient} />
      <div className="stack task-form">
        <dl className="profile-contacts">
          <dt>Телефон</dt><dd>{patient.phone || 'Не указан'}</dd>
          <dt>Направивший врач</dt>
          <dd>{referral ? doctorName(referral) : patient.referring_doctor_id ? 'Врач недоступен' : 'Без направления'}</dd>
        </dl>
        <button className="profile-edit" onClick={edit}>Изменить контакты и врача</button>
        <div className="workbench-actions">
          <button className="btn primary" onClick={add}><UiIcon name="plus" />Добавить исследование</button>
          <button className="btn" onClick={back}>Все пациенты</button>
        </div>
        <h3 className="profile-section">Исследования пациента</h3>
        <Results<ServerStudy> key={patient.id} path={`/staff/studies?patient_id=${patient.id}`}
          empty="У пациента пока нет исследований."
          render={study => <button onClick={() => open(study)}>
            <span><strong>{study.title}</strong><small>{new Date(study.created_at).toLocaleDateString('ru-RU')} · {study.modality} · {states[study.state]}</small></span>
            <UiIcon name="open" />
          </button>} />
      </div>
    </section>
  </TaskDialog>;
}
