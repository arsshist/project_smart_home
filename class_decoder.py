class LineDecoder:
    # self — текущий объект этого класса; self.имя — его атрибут
    # self.pending — изменяемый буфер байтов незаконченной строки, тип bytearray
    # self.discard — нужно ли пропускать остаток слишком длинной строки до newline
    # pending здесь — буфер; в Automation.pending — логический флаг режима

    def __init__(self):
        self.pending = bytearray()  # bytearray() — изменяемый буфер байтов незаконченной строки
        self.discard = False

    def feed(self, data):
        # data — новая порция байтов, byte — очередной байт. Значение 10 означает конец строки
        # lines — готовые строки. Неполная строка остаётся в pending до следующего вызова
        lines = []
        for byte in data:
            if byte == 10:  # При переборе bytes байт выдаётся числом. 10 соот /n
                if not self.discard:
                    lines.append(self.pending.decode('ascii', errors='replace').strip())  # decode() превращает байты в текст, errors='replace' заменяет недопустимые байты, strip() очищает края
                self.pending.clear()
                self.discard = False
            elif not self.discard:
                if len(self.pending) < 512:
                    self.pending.append(byte)
                else:
                    self.pending.clear()
                    self.discard = True 
        return lines

