function Logo() {
  const src = "/logo.png";
  // logo.png is 2x; width and height keep it at 1x where no parent sets a width.
  return <img src={src} alt="Logo" width={404} height={109} />;
}

export { Logo };
