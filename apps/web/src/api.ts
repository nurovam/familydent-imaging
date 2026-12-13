export type Account = { id: string; display_name: string; role: 'doctor' | 'imaging_staff' | 'platform_admin'; csrf_token: string };
export type ServerStudy = { id: string; patient_id: string; local_identifier: string; display_name: string; title: string; modality: string; state: string; created_at: string };
export type Page<T> = { items: T[]; total: number; limit: number; offset: number };
export type Clinic = { id: string; name: string };
export type Doctor = { id: string; display_name: string; clinic_id: string; clinic_name: string };

export class ApiError extends Error {
  status: number;
  code: string;
  constructor(status: number, code: string) { super(code); this.status = status; this.code = code; }
}

export async function api<T>(path: string, options: { method?: string; body?: unknown; csrf?: string; signal?: AbortSignal } = {}): Promise<T> {
  const response = await fetch(`/api${path}`, {
    method: options.method ?? 'GET', credentials: 'same-origin', signal: options.signal,
    headers: { ...(options.body ? { 'Content-Type': options.body instanceof Blob ? 'application/octet-stream' : 'application/json' } : {}), ...(options.csrf ? { 'X-CSRF-Token': options.csrf } : {}) },
    body: options.body instanceof Blob ? options.body : options.body ? JSON.stringify(options.body) : undefined,
  });
  if (!response.ok) {
    let code = 'SERVICE_UNAVAILABLE';
    try { code = (await response.json()).code ?? code; } catch { /* Reverse proxy may return an empty 502. */ }
    throw new ApiError(response.status, code);
  }
  return response.status === 204 ? undefined as T : response.json() as Promise<T>;
}

export function errorText(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.code === 'PASSWORD_INVALID') return 'Проверьте текущий пароль.';
    if (error.code === 'PASSWORD_UNCHANGED') return 'Укажите новый пароль, отличный от текущего.';
    if (error.code === 'FRESH_TOTP_REQUIRED') return 'Дождитесь нового кода в приложении администратора и введите его.';
    if (error.code === 'RECOVERY_INVALID') return 'Проверьте код восстановления. Если он истёк, обратитесь к администратору.';
    if (error.code === 'CHALLENGE_INVALID') return 'Начните вход заново. Если код восстановления уже использован, запросите новый у администратора.';
    if (error.code === 'ACCOUNT_UNAVAILABLE') return 'Сброс недоступен. Проверьте состояние аккаунта.';
    if (error.code === 'PATIENT_REVIEW_REQUIRED') return 'Откройте импорт заново и подтвердите ручную сверку.';
    if (error.code === 'PATIENT_MISMATCH') return 'PatientID конфликтует с анкетой. Публикация заблокирована.';
    if (error.code === 'REFERRAL_CHANGED') return 'Врач в анкете изменился. Откройте анкету заново.';
    if (error.code === 'REFERRAL_UNAVAILABLE' || error.code === 'ASSIGNMENT_UNAVAILABLE') return 'Назначение недоступно. Проверьте врача и клинику.';
    if (error.status === 429) return 'Слишком много попыток. Повторите через 15 минут.';
    if (error.status === 401) return 'Проверьте данные или повторите вход. Код мог истечь или уже использоваться.';
    if (error.status === 403) return 'Действие недоступно. Обновите страницу и проверьте права доступа.';
    if (error.status === 409) return 'Запись уже существует или состояние изменилось. Обновите данные.';
    if (error.status === 422) return 'Проверьте заполнение полей.';
  }
  return 'Сервис временно недоступен. Попробуйте ещё раз.';
}
