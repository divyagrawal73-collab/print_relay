# Print Relay: guide

## Set up in five steps

1. **Install** Print Relay on your site from the Frappe Cloud Marketplace.
2. **Add a Print Station** for the computer that has the printers, for example "Shop counter". Press *Download the agent* and unpack the file on that computer.
3. **Start the agent.** The computer needs Python 3.8 or newer. On Windows, get it from [python.org](https://www.python.org/downloads/); to print PDF files, also put [SumatraPDF](https://www.sumatrapdfreader.org) into the folder of the agent. Then follow the README.txt in the download. The station turns *Online* within a minute and shows its printers.
4. **Add the printers** you want to use with the *Add* button on the station. Choose *Receipt roll* for a receipt printer, and set its paper width (72 mm of an 80 mm roll can usually be printed on).
5. **Print a test page** from the printer with the *Test page* button.

The agent has to be running to print. It does not start with the computer by itself.

## Print by hand

Open a document and choose *Print to Printer* in its menu. It is also on the print preview and in the *Actions* of a list, for up to 200 documents at once. Your last choice is remembered.

## Print by itself

Add an **Auto Print Rule**. For example, for receipts at the till:

| Field | Value |
|---|---|
| Document type | POS Invoice |
| Event | Submitted |
| Printer | Till |
| Print format | your receipt format |

*Condition* limits the rule, for example `doc.grand_total > 100`. *Copies field* takes the number of copies from the document.

## Which print format?

- **Office paper:** any format.
- **Receipt roll:** a normal HTML format. The paper is cut to the length of the receipt. Formats made with the designer for A4 paper are refused, as they would be too small to read.
- **Labels and network printers:** a raw print format in the language of the printer (ZPL, TSPL, EPL, ESC/POS). See [raw printing](https://docs.frappe.io/framework/user/en/printing/raw-and-network-printing) in the Frappe guide.

## When something does not print

Open **Print Relay Jobs**. Every job says why it did not print.

| It says | What to do |
|---|---|
| Not connected | Start the agent on the computer of the station. |
| The printer did not answer | Is it on, and is its address right? Print Relay tries again by itself. |
| Unclear | It may have printed. Look at the printer, then press *Print again* if it did not. |
| Expired | Nobody could print it within 30 minutes. Press *Print again*. |
| This print format is ... mm wide | Choose a format that fits the roll. |
