type Props = {
  className?: string;
};

function GoogleCalendarIcon({ className }: Props) {
  return (
    <svg
      width="24"
      height="24"
      viewBox="0 0 24 24"
      fill="none"
      xmlns="http://www.w3.org/2000/svg"
      className={className}
      preserveAspectRatio="xMidYMid meet"
    >
      <rect x="3" y="4" width="18" height="17" rx="2" fill="#FFFFFF" />
      <path d="M5 4h14a2 2 0 0 1 2 2v3H3V6a2 2 0 0 1 2-2Z" fill="#4285F4" />
      <rect
        x="3"
        y="4"
        width="18"
        height="17"
        rx="2"
        stroke="#4285F4"
        strokeWidth="1.5"
      />
      <path d="M8 2.5v3M16 2.5v3" stroke="#1967D2" strokeWidth="1.5" />
      <path
        d="M7 12.5h2.5M11 12.5h2.5M15 12.5h2M7 16h2.5M11 16h2.5"
        stroke="#34A853"
        strokeWidth="1.8"
        strokeLinecap="round"
      />
      <path
        d="M15 16h2"
        stroke="#FBBC04"
        strokeWidth="1.8"
        strokeLinecap="round"
      />
    </svg>
  );
}

export { GoogleCalendarIcon };
