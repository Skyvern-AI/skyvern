type Props = {
  points: string[];
};

export function ResponsibilitiesSheet({ points }: Props) {
  return (
    <span className="absolute left-1/2 top-8 block h-[190px] w-[220px] -translate-x-1/2 -rotate-2 rounded-[10px] bg-white pl-5 pr-1 pt-3.5 shadow-[0_14px_30px_rgba(2,8,23,0.13),0_0_0_1px_rgba(148,163,184,0.22)] transition-transform duration-300 group-hover:-translate-y-1 group-hover:rotate-0 motion-reduce:transition-none md:w-[270px] md:pr-4">
      <span className="mb-1.5 block text-[13px] font-semibold leading-[18px] text-neutral-500">
        Responsibilities
      </span>
      {points.map((point, index) => (
        <span
          key={index}
          className="flex items-center gap-[9px] text-[13px] font-medium leading-[21px] text-neutral-800 md:text-[15px] md:leading-[25px]"
        >
          <span className="block size-[5px] shrink-0 rounded-full bg-neutral-800 opacity-45" />
          <span className="block truncate">{point}</span>
        </span>
      ))}
    </span>
  );
}
