# Print Relay

Print from Frappe and ERPNext straight to your printers, without the print dialog.

- **By itself.** "When a POS Invoice is submitted, print the receipt at the counter and a ticket in the kitchen." Rules can have conditions and take the number of copies from the document.
- **From any device.** Press *Print to Printer* on a phone in the warehouse and the label comes out next to the packing table. Lists print many documents at once.
- **Any printer.** Office printers with PDF formats, receipt and label printers with raw formats (ESC/POS, ZPL, TSPL, EPL). Normal HTML receipts work on 80 mm and 58 mm rolls too: the page is cut to the length of the receipt.
- **Your documents stay yours.** The computer next to the printer talks only to your own site. There is no print cloud in between, no extra subscription and no open port.
- **Never twice.** A power cut or a lost connection cannot make a job print twice. If the paper may or may not have come out, Print Relay says so and lets a person decide.

## How it works

1. Add a **Print Station**, one for each computer that has printers, and download its agent. It is one small Python file, included in this repository, that runs on Windows, Linux and macOS.
2. The station lists the printers it finds. Add the ones you want to use.
3. Print by hand, from a document, a list or the print preview, or add an **Auto Print Rule**.

Label and receipt printers with a network port (9100) need no driver: enter their address and any station on the same network prints to them.

**Print Relay Jobs** shows what was printed where, and why something was not. Whoever sent a document hears at once if it did not print.

## What it needs

- Frappe Framework 15 or 16. ERPNext is optional.
- On the computer with the printers: Python 3.8 or newer. To print PDF files on Windows, also [SumatraPDF](https://www.sumatrapdfreader.org) (free).

## Good to know

- A job that cannot be printed within 30 minutes is dropped, so a computer that was off all night does not print yesterday's papers. You can change the time in Print Relay Settings.
- Drafts and cancelled documents print only if Print Settings allows it.
- "Printed" means that the printer or the computer's print queue accepted the job. A printer that runs out of paper after that is shown by the printer itself.
- Raw formats that send bytes above 127, such as some cash drawer commands, need the text encoding ISO-8859-1 on the Station Printer.

## Security

- Each station has its own key. It can only fetch the jobs of that station and opens nothing else on your site. Downloading the agent again replaces the key.
- The agent sends its key only to your site, only over HTTPS, and does not follow redirects. Plain HTTP works on a local network only.
- Network printers must be on the local network and on ports 9100 to 9109, so a site can never use the agent to reach other machines.

- To notice new jobs without asking the site all the time, the agent looks at a tiny public file with a random name. It holds a counter and nothing about your documents.

## What has been tested

Frappe 15 and 16 with wkhtmltopdf, Chrome and PlutoPrint; the agent on Linux and on Windows Server 2025, with a PDF printer and a stand-in for a label printer. A range of real printers is still to come. Reports are welcome.

## Help

[Guide](docs/guide.md) · [Support](docs/support.md) · [Privacy](docs/privacy.md) · [Terms](docs/terms.md)

## Tests

```bash
python3 -m unittest discover -s tests/agent          # the agent, needs only Python
bench --site test.localhost run-tests --app print_relay
```

## License

GPL-3.0
