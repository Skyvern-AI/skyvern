type Props = {
  className?: string;
};

function OneDriveIcon({ className }: Props) {
  return (
    <svg
      viewBox="0 0 24 24"
      fill="none"
      xmlns="http://www.w3.org/2000/svg"
      className={className}
      aria-hidden="true"
    >
      <circle cx="9.5" cy="10.5" r="5.5" fill="#0364B8" />
      <circle cx="5" cy="14" r="4" fill="#0078D4" />
      <circle cx="16" cy="12" r="4" fill="#1490DF" />
      <path
        d="M5 18h14.5a3.5 3.5 0 0 0 .6-6.95A5 5 0 0 0 11 12.5L5 18Z"
        fill="#28A8EA"
      />
    </svg>
  );
}

export { OneDriveIcon };
