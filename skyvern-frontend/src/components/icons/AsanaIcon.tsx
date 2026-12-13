type Props = {
  className?: string;
};

function AsanaIcon({ className }: Props) {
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
      <circle cx="12" cy="6.5" r="4.5" fill="#F06A6A" />
      <circle cx="5.5" cy="16" r="4.5" fill="#F06A6A" />
      <circle cx="18.5" cy="16" r="4.5" fill="#F06A6A" />
    </svg>
  );
}

export { AsanaIcon };
