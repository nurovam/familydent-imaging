import { UiIcon } from './UiIcon';
import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import { api, errorText, type ServerStudy } from './api';
import { instanceLimitMiB, uploadDicom, uploadError } from './dicomUpload';

const reviewReasons: Record<string, string> = {
  ID_MISSING: 'В DICOM нет PatientID.',
  NAME_MISSING: 'В DICOM нет ФИО.',
  NAME_DIFFERENT: 'ФИО отличаются от анкеты.',
  BIRTH_MISSING: 'Не указана дата рождения.',
  BIRTH_DIFFERENT: 'Дата рождения отличается от анкеты.',
  DEIDENTIFIED: 'Файл помечен как обезличенный.',
};

type ImportJob = { patient_warnings: string[]; birth_date: string | null; dicom_patient_id: string | null; frames: number; can_resume: boolean; id: string; state: string; study_uid: string | null; instances: number; error_code: string | null };
const states: Record<string, string> = { UPLOADING: 'Загрузка не завершена', QUEUED: 'В очереди на проверку', REVIEW: 'Ожидает подтверждения', FAILED: 'Проверка не пройдена', PUBLISHED: 'Доступно врачу' };
const failures: Record<string, string> = {
  REVIEW_REJECTED: 'Импорт отклонён. Можно загрузить другой файл.',
  UPLOAD_CANCELLED: 'Загрузка отменена.',
  UPLOAD_EXPIRED: 'Прошло 24 часа без передачи данных. Начните заново.',
  MODALITY_MISMATCH: 'Тип снимка не совпадает с зарегистрированным исследованием.',
  INSTANCE_LIMIT: `При этой загрузке файл превысил допустимый размер. Текущий лимит на один файл после распаковки — ${instanceLimitMiB} МиБ.`,
  INVALID_DICOM: 'Не удалось прочитать DICOM. Проверьте, что в ZIP есть снимки одного исследования и нет вложений, кроме одного необязательного TXT.',
  WORKER_LIMIT: 'Обработка прервана. Если ошибка повторится, сообщите администратору.',
  PIXEL_LIMIT: 'Превышен лимит кадра (4096 по каждой стороне, 24 МиБ) или общий лимит пикселей (1 ГиБ).',
  UNSUPPORTED_TRANSFER_SYNTAX: 'Кодировка DICOM не поддерживается. Экспортируйте снимки в Little Endian без сжатия, RLE Lossless или JPEG Lossless SV1. Сжатие самого ZIP менять не нужно.',
  DICOM_CLASS_CONFLICT: 'Класс DICOM в заголовке файла отличается от класса изображения. Повторите экспорт из исходной программы.',
  UNSUPPORTED_SOP_CLASS: 'Класс объекта DICOM не поддерживается. Для КЛКТ выберите экспорт в CT Image Storage отдельными срезами или Enhanced CT.',
  DICOM_MODALITY_CONFLICT: 'Тип снимка в DICOM не соответствует классу объекта. Проверьте режим экспорта в исходной программе.',
  FRAME_LIMIT: 'В одном DICOM должно быть от 1 до 2048 кадров.',
  UNSUPPORTED_COLOR: 'Нужен монохромный DICOM с одним каналом (MONOCHROME1 или MONOCHROME2).',
  INVALID_BIT_DEPTH: 'Некорректная разрядность пикселей. Поддерживаются монохромные данные на 8 или 16 бит.',
  INVALID_FRAMES: 'Не удалось сверить число кадров и структуру DICOM.',
  INVALID_PIXELS: 'Не удалось прочитать пиксели или сверить их с параметрами кадров. Проверьте экспорт DICOM.',
  SIDECAR_LIMIT: 'Вместе с DICOM разрешён один сопроводительный TXT до 64 КиБ.',
  ARCHIVE_LIMIT: 'ZIP должен содержать от 1 до 2048 файлов общим объёмом до 1 ГиБ после распаковки.',
  ARCHIVE_IDENTITY_CONFLICT: 'В архиве уже есть исследование с этим UID и другим PatientID. Проверьте исходный экспорт и обратитесь к администратору.',
  ARCHIVE_FAILED: 'Не удалось сохранить исследование в архиве. Сообщите администратору.',
  ARCHIVE_FULL: 'Архив заполнен. Сообщите администратору.',
  LOCAL_STORAGE_LIMIT: 'Недостаточно места для обработки. Сообщите администратору.',
  UPLOAD_CHANGED: 'Контрольная сумма файла изменилась. Начните заново.',
  INVALID_PATIENT_ID: 'Неверный формат PatientID. Проверьте настройки экспорта DICOM.',
  PATIENT_MISMATCH: 'Данные пациента различаются между файлами или PatientID конфликтует с анкетой. Проверьте выбранного пациента и состав архива.',
  MIXED_STUDIES: 'Архив содержит разные исследования.',
  UNSAFE_ARCHIVE: 'Не удалось принять ZIP. Проверьте размер файлов, отсутствие записей папок, ссылок и пароля. Поддерживаются Store и Deflate.',
  UNSUPPORTED_DICOM: 'При этой попытке формат DICOM не прошёл проверку. Подробная причина не сохранилась.',
  STUDY_UID_CONFLICT: 'UID уже связан с другим исследованием.',
  STUDY_UID_MISMATCH: 'UID не совпадает с зарегистрированным исследованием.',
};

export function ImportTask({ study, csrf, onPublished }: { study: ServerStudy; csrf: string; onPublished: () => Promise<void> }) {
  const [jobs, setJobs] = useState<ImportJob[]>([]);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const [confirmedJob, setConfirmedJob] = useState('');
  const [manualJob, setManualJob] = useState('');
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
  const reasons = active?.patient_warnings ?? [];
  const manual = reasons.length > 0;
  const canPublish = active && confirmedJob === active.id && (!manual || manualJob === active.id);

  async function publishReview() {
    if (!active || !canPublish || busy) return;
    setBusy(true);
    setMessage('');
    try {
      await api(`/staff/studies/${study.id}/imports/${active.id}/publish`, {
        method: 'POST', csrf,
        body: { confirmed: true, manual_patient_confirmed: manualJob === active.id },
      });
      await reload();
      await onPublished();
    } catch (e) { setMessage(errorText(e)); } finally { setBusy(false); }
  }

  async function rejectReview() {
    if (!active || !window.confirm('Отклонить импорт? Файлы не будут опубликованы.')) return;
    setBusy(true);
    try {
      await api(`/staff/studies/${study.id}/imports/${active.id}/reject`, { method: 'POST', csrf });
      setConfirmedJob('');
      setManualJob('');
      await reload();
      setMessage('');
    } catch (e) { setMessage(errorText(e)); } finally { setBusy(false); }
  }
  const phase = jobs.some(j => j.state === 'PUBLISHED') ? 2 : jobs.some(j => ['QUEUED', 'REVIEW'].includes(j.state)) ? 1 : 0;
  return <section className="panel panel-pad task-panel import-task"><h2>Импорт DICOM</h2><p className="task-context">{study.title} · {study.local_identifier}</p><ol className="import-steps" aria-label="Этапы импорта">{['Загрузка', 'Проверка', 'Готово'].map((name, index) => <li key={name} className={index === phase ? 'active' : index < phase ? 'complete' : ''} aria-current={index === phase ? 'step' : undefined}><span>{index < phase ? <UiIcon name="check" /> : index + 1}</span>{name}</li>)}</ol>{!active && <p className="form-intro">Только синтетические снимки. ZIP до 1 ГиБ. Каждый файл DICOM, в том числе внутри ZIP, — до {instanceLimitMiB} МиБ после распаковки. Один TXT до 64 КиБ пропускается. Врач получит только DICOM после подтверждения.</p>}
    {study.state === 'REGISTERED' && (!incomplete || incomplete.can_resume) && !jobs.some(j => ['QUEUED', 'REVIEW', 'PUBLISHED'].includes(j.state)) && <form className="stack task-form" onSubmit={upload}><label className="dicom-dropzone"><UiIcon name="upload" /><strong>{fileName || 'Выберите DICOM или ZIP'}</strong><span>{fileName ? 'Нажмите, чтобы заменить файл' : 'Один файл или архив'}</span><span className="file-picker-label">Выбрать файл</span><input name="dicom" type="file" aria-label="DICOM или ZIP" accept=".dcm,.dicom,.zip" disabled={busy} onChange={event => setFileName(event.target.files?.[0]?.name ?? '')} required /></label><button className="btn primary" disabled={busy}>{busy ? 'Загрузка…' : incomplete ? 'Продолжить загрузку' : 'Загрузить на проверку'}</button></form>}
    {jobs.slice(0, 1).map(job => <div key={job.id} className={`import-status ${job.state === 'FAILED' ? 'is-error' : job.state === 'PUBLISHED' ? 'is-published' : ''}`}><div className="import-status-title"><UiIcon name={job.state === 'PUBLISHED' ? 'check' : job.state === 'FAILED' ? 'shield' : 'studies'} /><strong>{states[job.state]}</strong></div>
      {job.state === 'UPLOADING' && !busy && (job.can_resume ? <>
        <p>Выберите исходный файл. Принятые части сохраняются на 24 часа.</p>
        <button type="button" className="btn" onClick={cancelUpload}>Отменить загрузку</button>
      </> : <p>Продолжить передачу может сотрудник, начавший загрузку.</p>)}
      {job.state === 'FAILED' && <p>{failures[job.error_code ?? ''] ?? 'Файл не прошёл проверку. Проверьте DICOM и ограничения импорта.'}</p>}{job.study_uid && <p className="dicom-uid">Study UID: {job.study_uid}<br />Файлов: {job.instances} · Кадров: {job.frames}</p>}</div>)}
    {active && <div className="stack"><p className="task-context">{study.display_name}{active.birth_date && ' · ' + active.birth_date.split('-').reverse().join('.')}</p>
      {active.dicom_patient_id && <p className="task-context">PatientID в DICOM: {active.dicom_patient_id}</p>}
      {manual && <>
        <div className="patient-review" role="alert">
          <strong>Нужна ручная сверка</strong>
          <p>{reasons.map(code => reviewReasons[code] ?? 'Не удалось сверить данные.').join(' ')}</p>
          <p>Проверьте направление и запись в исходной системе. Если есть сомнения, отклоните импорт.</p>
        </div>
        <label className="review-confirm">
          <input type="checkbox" disabled={busy} checked={manualJob === active.id} onChange={e => setManualJob(e.target.checked ? active.id : '')} />
          <span>Я сверил исследование в исходной системе. Подтверждение запишется в журнал и относится только к этому исследованию.</span>
        </label>
      </>}
      <label className="review-confirm">
        <input type="checkbox" disabled={busy} checked={confirmedJob === active.id} onChange={e => setConfirmedJob(e.target.checked ? active.id : '')} />
        <span>Я сверил данные с направлением. Файлы относятся к пациенту {study.display_name} и этому исследованию.</span>
      </label>
      <button className="btn primary" disabled={!canPublish || busy} onClick={publishReview}>Подтвердить исследование</button>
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
