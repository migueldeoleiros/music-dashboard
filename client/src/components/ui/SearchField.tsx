import type { InputHTMLAttributes } from 'react'
import { Icon } from './Icon'

export type SearchFieldProps = Omit<InputHTMLAttributes<HTMLInputElement>, 'type' | 'value' | 'onChange' | 'aria-label'> & {
  /** Required accessible name (there is no visible label). */
  label: string
  value: string
  onValueChange: (value: string) => void
}

/** Search input with a leading decorative Material search icon. Debounce/min-length belong to the caller. */
export function SearchField({ label, value, onValueChange, className = '', placeholder = label, ...rest }: SearchFieldProps) {
  return <div className={`search-field ${className}`.trim()}>
    <Icon name="search" size={20} />
    <input {...rest} type="search" aria-label={label} placeholder={placeholder} autoComplete="off" value={value} onChange={event => onValueChange(event.target.value)} />
  </div>
}
