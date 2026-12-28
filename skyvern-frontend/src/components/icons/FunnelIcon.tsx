type Props = {
  className?: string;
  filled?: boolean;
};

function FunnelIcon({ className, filled = false }: Props) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      width="15"
      height="15"
      viewBox="0 0 15 15"
      fill="none"
      className={className}
      aria-hidden
    >
      <path
        d="M2 3H13L8.75 8.25V12L6.25 10.75V8.25L2 3Z"
        stroke="currentColor"
        fill={filled ? "currentColor" : "none"}
        strokeLinejoin="round"
      />
    </svg>
  );
}

export { FunnelIcon };
