import { useEffect, useRef, useState } from 'react';

export interface ConfirmOptions {
  title: string;
  message: string;
  confirmLabel: string;
  danger?: boolean;
  requireText?: string;
  placeholder?: string;
}

interface ConfirmDialogProps {
  options: ConfirmOptions | null;
  onResolve: (confirmed: boolean, typed?: string) => void;
}

export function ConfirmDialog({ options, onResolve }: ConfirmDialogProps) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const [typed, setTyped] = useState('');

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (options) {
      setTyped('');
      if (!dialog.open) dialog.showModal();
    } else if (dialog.open) {
      dialog.close();
    }
  }, [options]);

  if (!options) return <dialog ref={dialogRef} className="confirm-dialog" />;

  const canConfirm = !options.requireText || typed.trim() === options.requireText;

  return (
    <dialog
      ref={dialogRef}
      className="confirm-dialog"
      onCancel={(event) => {
        event.preventDefault();
        onResolve(false);
      }}
    >
      <h2>{options.title}</h2>
      <p>{options.message}</p>
      {options.requireText && (
        <input
          type="text"
          value={typed}
          onChange={(e) => setTyped(e.target.value)}
          placeholder={options.placeholder || options.requireText}
          aria-label="确认输入"
          autoFocus
        />
      )}
      <div className="dialog-actions">
        <button type="button" className="button quiet" onClick={() => onResolve(false)}>
          取消
        </button>
        <button
          type="button"
          className={`button ${options.danger ? 'danger' : 'primary'}`}
          disabled={!canConfirm}
          onClick={() => onResolve(true, typed.trim())}
        >
          {options.confirmLabel}
        </button>
      </div>
    </dialog>
  );
}
