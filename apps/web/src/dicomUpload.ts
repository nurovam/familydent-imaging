import { api, ApiError, errorText } from './api';

export const instanceLimitMiB = 512;
const chunkSize = 4 * 1024 ** 2;
type Progress = { id: string; next_chunk: number; state: 'UPLOADING' | 'QUEUED' };

export async function uploadDicom(file: File, path: string, csrf: string, signal: AbortSignal, show: (text: string) => void) {
  const zip = file.name.toLowerCase().endsWith('.zip');
  if (file.size > (zip ? 1024 : instanceLimitMiB) * 1024 ** 2) throw new ApiError(413, 'UPLOAD_LIMIT');
  const hashes: string[] = [];
  const count = Math.ceil(file.size / chunkSize);
  const part = (index: number) => file.slice(index * chunkSize, (index + 1) * chunkSize);
  for (let index = 0; index < count; index++) {
    signal.throwIfAborted();
    show(`Проверка файла · ${index + 1} из ${count}`);
    const digest = await crypto.subtle.digest('SHA-256', await part(index).arrayBuffer());
    hashes.push(Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join(''));
  }
  const start = await api<Progress>(path, {
    method: 'POST', csrf, signal, body: { size: file.size, kind: zip ? 'zip' : 'dicom', hashes },
  });
  for (let index = start.next_chunk; index < count; index++) {
    show(`Загрузка · ${Math.floor(index / count * 100)} %`);
    await api<Progress>(`${path}/${start.id}/chunks/${index}`, { method: 'PUT', csrf, signal, body: part(index) });
  }
}

export function uploadError(error: unknown) {
  if (error instanceof ApiError) {
    if (error.code === 'QUEUE_FULL') return 'Очередь заполнена. Повторите после завершения другой загрузки.';
    if (error.status === 507) return 'Недостаточно места в хранилище. Обратитесь к администратору.';
    if (error.status === 413) return `Максимальный размер DICOM — ${instanceLimitMiB} МиБ, ZIP — 1 ГиБ.`;
    if (error.code === 'IMPORT_EXISTS') return 'Уже есть активная загрузка. Для продолжения выберите тот же файл.';
    if (error.code === 'CHUNK_MISMATCH') return 'Контрольная сумма не совпала. Повторно выберите исходный файл.';
    if (error.status !== 408) return errorText(error);
  }
  return 'Передача прервана. Выберите тот же файл и продолжите загрузку.';
}
