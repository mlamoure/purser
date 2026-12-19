import { useState, type InputHTMLAttributes } from "react";
import { Input } from "./ui";

const DAY = /^\d{4}-\d{2}-\d{2}$/;

/** A date a person is typing is complete once its year has four significant
 * digits: Chrome hands over "0002-06-30" after the first digit of the year. */
const complete = (value: string) => DAY.test(value) && Number(value.slice(0, 4)) >= 1900;

/** A date field that hands its day over once it is whole, not on every
 * keystroke (#1344): on a complete date, or when the field loses focus (an
 * emptied field then hands over ""). What is typed in between stays in the
 * field only. */
export function DateInput({ value, onCommit, ...props }: Omit<InputHTMLAttributes<HTMLInputElement>, "value" | "onChange" | "type"> & {
  value: string;
  onCommit: (value: string) => void;
}) {
  const [text, setText] = useState(value);
  const [shown, setShown] = useState(value);
  // A new value from outside (another control, a cleared period) replaces
  // what is in the field.
  if (value !== shown) {
    setShown(value);
    setText(value);
  }
  return (
    <Input
      {...props}
      type="date"
      value={text}
      onChange={(e) => {
        setText(e.target.value);
        if (e.target.value !== value && complete(e.target.value)) onCommit(e.target.value);
      }}
      onBlur={(e) => {
        props.onBlur?.(e);
        if (text !== value && (text === "" || DAY.test(text))) onCommit(text);
      }}
    />
  );
}
