"use client";

import { useEffect, useRef } from "react";

interface ExternalReviewSubtitleDialogProps {
  open: boolean;
  count: number;
  onChoose: (replaceSubtitles: boolean) => void;
  onDismiss: () => void;
}

export function ExternalReviewSubtitleDialog({
  open,
  count,
  onChoose,
  onDismiss,
}: ExternalReviewSubtitleDialogProps) {
  const dialogRef = useRef<HTMLDialogElement>(null);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (open && !dialog.open) dialog.showModal();
    if (!open && dialog.open) dialog.close();
  }, [open]);

  return (
    <dialog
      ref={dialogRef}
      className="external-review-dialog"
      aria-labelledby="external-review-dialog-title"
      onCancel={(event) => {
        event.preventDefault();
        onDismiss();
      }}
    >
      <h2 id="external-review-dialog-title">외부 검수 결과를 자막에 반영할까요?</h2>
      <p>{count}건의 외부 검수는 어느 쪽을 선택해도 실행됩니다.</p>
      <p>아니오를 선택하면 현재 2차 번역 자막을 유지합니다.</p>
      <div className="external-review-dialog-actions">
        <button type="button" className="btn sec" onClick={onDismiss}>닫기</button>
        <button type="button" className="btn sec" onClick={() => onChoose(false)}>아니오, 유지</button>
        <button type="button" className="btn" onClick={() => onChoose(true)}>예, 교체</button>
      </div>
    </dialog>
  );
}
