import { useEffect, useRef, type RefObject } from 'react';

const FOCUSABLE = "a[href], audio[controls], button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled), [tabindex='0']";

/**
 * Đưa tiêu điểm vào hộp thoại đang mở, giữ phím Tab ở trong, đóng bằng Escape và trả tiêu điểm về chỗ cũ.
 * Hộp thoại cần tabIndex={-1} để nhận tiêu điểm khi chưa có nút nào.
 */
export function useDialogFocus(dialogRef: RefObject<HTMLElement | null>, isOpen: boolean, onClose: () => void) {
  const onCloseRef = useRef(onClose);
  useEffect(() => {
    onCloseRef.current = onClose;
  });

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!isOpen || !dialog) return;
    const opener = document.activeElement as HTMLElement | null;
    const focusable = () => Array.from(dialog.querySelectorAll<HTMLElement>(FOCUSABLE));
    (focusable()[0] ?? dialog).focus();

    function handleKeyDown(event: KeyboardEvent) {
      // Hộp thoại con đang mở thì để nó tự lo bàn phím.
      if (!dialog || dialog.querySelector('[aria-modal="true"]')) return;
      if (event.key === 'Escape') {
        onCloseRef.current();
        return;
      }
      if (event.key !== 'Tab') return;
      const items = focusable();
      // Trình phát âm thanh có nhiều nút bên trong; handleFocusIn lo khi tiêu điểm ra khỏi nó.
      if (document.activeElement instanceof HTMLAudioElement) return;
      const edge = event.shiftKey ? items[0] : items[items.length - 1];
      const active = document.activeElement;
      if (!edge || active === edge || active === dialog || !dialog.contains(active)) {
        event.preventDefault();
        (event.shiftKey ? items[items.length - 1] : items[0])?.focus();
      }
    }

    function handleFocusIn(event: FocusEvent) {
      if (!dialog || dialog.contains(event.target as Node)) return;
      (focusable()[0] ?? dialog).focus();
    }

    document.addEventListener('keydown', handleKeyDown);
    document.addEventListener('focusin', handleFocusIn);
    return () => {
      document.removeEventListener('keydown', handleKeyDown);
      document.removeEventListener('focusin', handleFocusIn);
      opener?.focus();
    };
  }, [dialogRef, isOpen]);
}
