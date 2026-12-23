interface AuthMessageProps {
  type: 'error' | 'success';
  message: string;
  onClose: () => void;
}

export function AuthMessage({ type, message, onClose }: AuthMessageProps) {
  return (
    <div className={type === 'error' ? 'auth-error' : 'auth-success'} role={type === 'error' ? 'alert' : 'status'}>
      <span>{message}</span>
      <button type="button" onClick={onClose} className="error-close-btn" aria-label="Đóng thông báo">&times;</button>
    </div>
  );
}
