import { useRef } from 'react';
import { useDialogFocus } from '../../hooks/useDialogFocus';
import { SessionDetailPanel, type SessionDetailData } from './SessionDetailPanel';

interface SessionDetailModalProps {
  session: SessionDetailData;
  onClose: () => void;
}

export function SessionDetailModal({ session, onClose }: SessionDetailModalProps) {
  const dialogRef = useRef<HTMLDivElement>(null);
  useDialogFocus(dialogRef, true, onClose);

  return (
    <div className="session-detail-modal-backdrop" role="presentation" onClick={onClose}>
      <div
        ref={dialogRef}
        className="session-detail-modal"
        role="dialog"
        aria-modal="true"
        tabIndex={-1}
        aria-labelledby="session-detail-modal-title"
        onClick={(event) => event.stopPropagation()}
      >
        <header className="session-detail-modal-header">
          <div>
            <span className="session-detail-eyebrow">Chi tiết phiên làm việc</span>
            <h2 id="session-detail-modal-title">{session.name || 'Không có tiêu đề'}</h2>
          </div>
          <button className="close-overlay-btn" onClick={onClose} aria-label="Đóng chi tiết phiên">
            &times;
          </button>
        </header>

        <div className="session-detail-modal-body">
          <SessionDetailPanel session={session} variant="inline" />
        </div>
      </div>
    </div>
  );
}
