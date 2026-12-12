import { UiIcon } from './UiIcon';
import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import { api, errorText, type ServerStudy } from './api';
import { instanceLimitMiB, uploadDicom, uploadError } from './dicomUpload';

type ImportJob = { birth_date: string | null; dicom_patient_id: string | null; frames: number; can_resume: boolean; id: string; state: string; study_uid: string | null; instances: number; error_code: string | null };
const states: Record<string, string> = { UPLOADING: 'Загрузка не завершена', QUEUED: 'В очереди на проверку', REVIEW: 'Ожидает подтверждения', FAILED: 'Проверка не пройдена', PUBLISHED: 'Доступно врачу' };
const failures: Record<string, string> = {
  REVIEW_REJECTED: 'Импорт отклонён. Можно загрузить другой файл.',
  UPLOAD_CANCELLED: 'Загрузка отменена.',
  UPLOAD_EXPIRED: 'Прошло 24 часа без передачи данных. Начните заново.',
  MODALITY_MISMATCH: 'Тип снимка не совпадает с зарегистрированным исследованием.',
  INSTANCE_LIMIT: `При этой загрузке файл превысил допустимый размер. Текущий лимит на один файл после распаковки — ${instanceLimitMiB} МиБ.`,
  INVALID_DICOM: 'Не удалось прочитать DICOM. Убедитесь, что в ZIP только снимки одного исследования без дополнительных файлов.',
  PIXEL_LIMIT: 'Превышен размер кадра или общий объём распакованных пикселей.',
  INVALID_FRAMES: 'Не удалось сверить число кадров и структуру DICOM.',
  INVALID_PIXELS: 'Размер данных снимка не совпадает с параметрами кадров.',
  ARCHIVE_LIMIT: 'ZIP должен содержать от 1 до 2048 файлов общим объёмом до 1 ГиБ после распаковки.',
  ARCHIVE_FAILED: 'Не удалось сохранить исследование в архиве. Сообщите администратору.',
  ARCHIVE_FULL: 'Архив заполнен. Сообщите администратору.',
  LOCAL_STORAGE_LIMIT: 'Недостаточно места для обработки. Сообщите администратору.',
  UPLOAD_CHANGED: 'Контрольная сумма файла изменилась. Начните заново.',
  PATIENT_MISMATCH: 'Не удалось сверить пациента. Проверьте ФИО, дату рождения и PatientID в файлах DICOM.', MIXED_STUDIES: 'Архив содержит разные исследования.', UNSAFE_ARCHIVE: 'Не удалось принять ZIP. Проверьте размер файлов, отсутствие записей папок, ссылок и пароля. Поддерживаются Store и Deflate.', UNSUPPORTED_DICOM: 'Этот формат DICOM пока не поддерживается.', STUDY_UID_CONFLICT: 'UID уже связан с другим исследованием.', STUDY_UID_MISMATCH: 'UID не совпадает с зарегистрированным исследованием.' };

export function ImportTask({ study, csrf, onPublished }: { study: ServerStudy; csrf: string; onPublished: () => Promise<void> }) {
  const [jobs, setJobs] = useState<ImportJob[]>([]);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const [confirmed, setConfirmed] = useState(false);
  const [fileName, setFileName] = useState('');
  const reload = useCallback(async () => setJobs(await api<ImportJob[]>(`/staff/studies/${study.id}/imports`)), [study.id]);
  useEffect(() => { const controller = new AbortController(); api<ImportJob[]>(`/staff/studies/${study.id}/imports`, { signal: controller.signal }).then(setJobs).catch(e => { if (!controller.signal.aborted) setMessage(errorText(e)); }); return () => controller.abort(); }, [study.id]);
  useEffect(() => {
    if (!jobs.some(job => job.state === 'QUEUED')) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function poll() {
      try {
        const updated = await api<ImportJob[]>(`/staff/studies/${study.id}/imports`, { signal: controller.signal });
        if (!controller.signal.aborted) { setMessage(''); setJobs(updated); }
      } catch (error) {
        if (!controller.signal.aborted) {
          setMessage(errorText(error));
          timer = setTimeout(poll, 5000);
        }
      }
    }
    timer = setTimeout(poll, 2000);
    return () => { controller.abort(); clearTimeout(timer); };
  }, [jobs, study.id]);
  const path = `/staff/studies/${study.id}/uploads`;
  const incomplete = jobs.find(job => job.state === 'UPLOADING');
  const transfer = useRef<AbortController | null>(null);
  useEffect(() => () => transfer.current?.abort(), [study.id]);

  async function upload(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const file = new FormData(form).get('dicom');
    if (!(file instanceof File) || !file.size) { setMessage('Выберите непустой файл.'); return; }
    const controller = new AbortController();
    transfer.current = controller;
    setBusy(true);
    try {
      await uploadDicom(file, path, csrf, controller.signal, setMessage);
      form.reset();
      setFileName('');
      setMessage('');
    } catch (e) {
      if (!controller.signal.aborted) setMessage(uploadError(e));
    } finally {
      if (!controller.signal.aborted) {
        try { await reload(); } catch (e) { setMessage(errorText(e)); }
        setBusy(false);
      }
    }
  }

  async function cancelUpload() {
    if (!incomplete?.can_resume) return;
    setBusy(true);
    try {
      await api(`${path}/${incomplete.id}/cancel`, { method: 'POST', csrf });
      await reload();
      setMessage('');
    } catch (e) { setMessage(errorText(e)); } finally { setBusy(false); }
  }
  const active = jobs.find(j => j.state === 'REVIEW');
  async function rejectReview() {
    if (!active || !window.confirm('Отклонить импорт? Файлы не будут опубликованы.')) return;
    setBusy(true);
    try {
      await api(`/staff/studies/${study.id}/imports/${active.id}/reject`, { method: 'POST', csrf });
      setConfirmed(false);
      await reload();
      setMessage('');
    } catch (e) { setMessage(errorText(e)); } finally { setBusy(false); }
  }
  const phase = jobs.some(j => j.state === 'PUBLISHED') ? 2 : jobs.some(j => ['QUEUED', 'REVIEW'].includes(j.state)) ? 1 : 0;
  return <section className="panel panel-pad task-panel import-task"><h2>Импорт DICOM</h2><p className="task-context">{study.title} · {study.local_identifier}</p><ol className="import-steps" aria-label="Этапы импорта">{['Загрузка', 'Проверка', 'Готово'].map((name, index) => <li key={name} className={index === phase ? 'active' : index < phase ? 'complete' : ''} aria-current={index === phase ? 'step' : undefined}><span>{index < phase ? <UiIcon name="check" /> : index + 1}</span>{name}</li>)}</ol><p className="form-intro">Только синтетические снимки. ZIP до 1 ГиБ. Каждый файл DICOM, в том числе внутри ZIP, — до {instanceLimitMiB} МиБ после распаковки. Файлы станут доступны врачу после проверки и подтверждения.</p>
    {study.state === 'REGISTERED' && (!incomplete || incomplete.can_resume) && !jobs.some(j => ['QUEUED', 'REVIEW', 'PUBLISHED'].includes(j.state)) && <form className="stack task-form" onSubmit={upload}><label className="dicom-dropzone"><UiIcon name="upload" /><strong>{fileName || 'Выберите DICOM или ZIP'}</strong><span>{fileName ? 'Нажмите, чтобы заменить файл' : 'Один файл или архив'}</span><span className="file-picker-label">Выбрать файл</span><input name="dicom" type="file" aria-label="DICOM или ZIP" accept=".dcm,.dicom,.zip" disabled={busy} onChange={event => setFileName(event.target.files?.[0]?.name ?? '')} required /></label><button className="btn primary" disabled={busy}>{busy ? 'Загрузка…' : incomplete ? 'Продолжить загрузку' : 'Загрузить на проверку'}</button></form>}
    {jobs.map(job => <div key={job.id} className={`import-status ${job.state === 'FAILED' ? 'is-error' : job.state === 'PUBLISHED' ? 'is-published' : ''}`}><div className="import-status-title"><UiIcon name={job.state === 'PUBLISHED' ? 'check' : job.state === 'FAILED' ? 'shield' : 'studies'} /><strong>{states[job.state]}</strong></div>
      {job.state === 'UPLOADING' && !busy && (job.can_resume ? <>
        <p>Выберите исходный файл. Принятые части сохраняются на 24 часа.</p>
        <button type="button" className="btn" onClick={cancelUpload}>Отменить загрузку</button>
      </> : <p>Продолжить передачу может сотрудник, начавший загрузку.</p>)}
      {job.state === 'FAILED' && <p>{failures[job.error_code ?? ''] ?? 'Файл не прошёл проверку. Проверьте DICOM и ограничения импорта.'}</p>}{job.study_uid && <p className="dicom-uid">Study UID: {job.study_uid}<br />Файлов: {job.instances} · Кадров: {job.frames}</p>}</div>)}
    {active && <div className="stack"><p className="task-context">{study.display_name}{active.birth_date && ' · ' + active.birth_date.split('-').reverse().join('.')}</p>
      <p className="task-context">PatientID в DICOM: {active.dicom_patient_id}</p>
      <label className="review-confirm"><input type="checkbox" checked={confirmed} onChange={e => setConfirmed(e.target.checked)} />Я сверил данные с направлением. Файлы относятся к пациенту {study.display_name} и этому исследованию.</label><button className="btn primary" disabled={!confirmed || busy} onClick={async () => { setBusy(true); try { await api(`/staff/studies/${study.id}/imports/${active.id}/publish`, { method: 'POST', csrf, body: { confirmed: true } }); await reload(); await onPublished(); } catch (e) { setMessage(errorText(e)); } finally { setBusy(false); } }}>Подтвердить исследование</button>
      <button className="btn" disabled={busy} onClick={rejectReview}>Отклонить импорт</button></div>}
    <p className="form-feedback" role="status">{message}</p></section>;
}

type Imaging = { viewer_url: string; zip_url: string; instances: { id: string }[] };
export function DoctorImaging({ study }: { study: ServerStudy }) {
  const [data, setData] = useState<Imaging | null>(null);
  const [error, setError] = useState('');
  useEffect(() => { if (study.state !== 'READY') return; const controller = new AbortController(); api<Imaging>(`/doctor/studies/${study.id}/imaging`, { signal: controller.signal }).then(setData).catch(e => { if (!controller.signal.aborted) setError(errorText(e)); }); return () => controller.abort(); }, [study.id, study.state]);
  if (study.state !== 'READY') return <p className="muted">Снимки ещё не подтверждены сотрудником. Просмотр и скачивание пока недоступны.</p>;
  return <>{error && <p className="error" role="alert">{error}</p>}{data && <><p className="muted">Синтетическое исследование · {data.instances.length} файлов. Тестовый просмотр, не для диагностики.</p><div className="workbench-actions study-actions"><a className="btn primary" href={data.viewer_url} target="_blank" rel="noreferrer"><UiIcon name="studies" />Открыть просмотр</a><a className="btn" href={data.zip_url} download><UiIcon name="download" />Скачать DICOM</a></div></>}</>;
}
