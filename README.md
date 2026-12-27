# Grant calls page

`update_grants.py` checks the funder websites every day on GitHub and rebuilds `index.html`.

## Set up (once)

1. On GitHub, open the repository for your website.
2. Choose **Add file > Upload files**, drag in the whole `grants` folder and commit.
3. Choose **Add file > Create new file**. For the name, type `.github/workflows/update-grants.yml`
   (typing each `/` creates the folder). Paste in the contents of `update-grants.yml` and commit.
4. Open the **Actions** tab, choose **Update grant calls**, then **Run workflow**. Allow up to 40 minutes.
5. Open `/grants/` on your website on your iPhone. To keep it handy, use Safari's Share button, then **Add to Home Screen**.

If step 4 fails with a permissions error when saving, go to **Settings > Actions > General >
Workflow permissions** and choose **Read and write permissions**.

If the run succeeds but the live page does not change, look at **Settings > Pages > Source**. If your
site is published by its own GitHub Actions workflow, run that workflow after this one.

## Read the results

Click a finished run in the Actions tab for a table showing what happened with each funder:

- **Found calls**: dates were read.
- **Nothing readable**: the site opened but had no clearly labelled future deadline.
- **FAILED**: the site could not be opened, does not allow automated visits, or has changed layout.

If a check fails, earlier results stay on the page until their deadlines pass.

## Add or correct a call by hand

Edit `manual.csv`. Saving it on GitHub starts an update.

    funder,call,opens,deadline,amount,link
    Fight for Sight,Example call,04/01/2027,26/02/2027,"Up to £15,000",https://example.org/call

- Dates are DD/MM/YYYY. Leave a cell empty if you don't know it.
- Put quotes around any cell that contains a comma.
- To correct a call found automatically, use the same link, or leave the link empty and use the same call name.
- To remove a call found automatically, put `hide` in the deadline column.

## Change where it looks

`sources.json` holds each funder's starting addresses (`start`) and its regular schemes.
Adding the exact address of a funder's grants page to the front of `start` gives the best results.

## Hide or keep calls

In `sources.json`, a call is hidden if its name contains anything in `hide_words`, unless it also
contains something in `keep_words`. Matching ignores capitals, and a `*` at the end matches any ending
(`crop*` matches "crops"). Hidden calls stay listed at the bottom of the page.
