using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

namespace Eir.Desktop
{
    internal static class Program
    {
        [STAThread]
        private static void Main()
        {
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);

            string projectRoot = Path.GetFullPath(Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "..", ".."));
            string checkoutId;
            using (SHA256 hash = SHA256.Create())
            {
                checkoutId = BitConverter.ToString(hash.ComputeHash(Encoding.UTF8.GetBytes(projectRoot.ToUpperInvariant())));
            }

            bool firstInstance;
            using (var instance = new Mutex(true, @"Local\EirDesktop-" + checkoutId, out firstInstance))
            {
                if (!firstInstance)
                {
                    MessageBox.Show("Eir is already open for this checkout.", "Eir", MessageBoxButtons.OK, MessageBoxIcon.Information);
                    return;
                }

                try
                {
                    using (var window = new EirWindow(projectRoot))
                    {
                        Application.Run(window);
                    }
                }
                finally
                {
                    instance.ReleaseMutex();
                }
            }
        }
    }

    internal sealed class EirWindow : Form
    {
        private readonly EirBackend backend;
        private readonly string projectRoot;
        private readonly Label startupMessage;
        private readonly WebView2 webView;
        private CancellationTokenSource startupCancellation;
        private Uri appUri;
        private bool closing;

        internal EirWindow(string projectRoot)
        {
            this.projectRoot = projectRoot;
            backend = new EirBackend(projectRoot);

            Text = "Eir";
            StartPosition = FormStartPosition.CenterScreen;
            ClientSize = new Size(1280, 850);
            MinimumSize = new Size(640, 480);
            AutoScaleMode = AutoScaleMode.Dpi;

            var menu = new MenuStrip();
            var fileMenu = new ToolStripMenuItem("&File");
            var exportsItem = new ToolStripMenuItem("Open &exports folder");
            exportsItem.Click += OpenExportsFolder;
            fileMenu.DropDownItems.Add(exportsItem);
            menu.Items.Add(fileMenu);
            MainMenuStrip = menu;

            startupMessage = new Label
            {
                Dock = DockStyle.Fill,
                Padding = new Padding(24),
                TextAlign = ContentAlignment.MiddleCenter,
                Text = "Starting Eir…"
            };
            webView = new WebView2 { Dock = DockStyle.Fill, Visible = false };

            Controls.Add(webView);
            Controls.Add(startupMessage);
            Controls.Add(menu);
            Shown += StartEir;
        }

        private async void StartEir(object sender, EventArgs args)
        {
            startupCancellation = new CancellationTokenSource();
            try
            {
                appUri = await backend.StartAsync(startupCancellation.Token);
                if (closing)
                {
                    return;
                }

                var environment = await CoreWebView2Environment.CreateAsync(
                    userDataFolder: Path.Combine(projectRoot, "desktop", "bin", "WebView2"));
                if (closing)
                {
                    return;
                }

                await webView.EnsureCoreWebView2Async(environment);
                if (closing)
                {
                    return;
                }

                webView.CoreWebView2.NavigationStarting += HandleNavigation;
                webView.CoreWebView2.NewWindowRequested += HandleNewWindow;
                webView.CoreWebView2.NavigationCompleted += HandleInitialNavigation;
                webView.CoreWebView2.Navigate(appUri.AbsoluteUri);
            }
            catch (Exception error)
            {
                if (!closing)
                {
                    ShowStartupFailure(error.Message);
                }
            }
            finally
            {
                startupCancellation.Dispose();
                startupCancellation = null;
            }
        }

        private void HandleInitialNavigation(object sender, CoreWebView2NavigationCompletedEventArgs args)
        {
            webView.CoreWebView2.NavigationCompleted -= HandleInitialNavigation;
            if (args.IsSuccess)
            {
                startupMessage.Visible = false;
                webView.Visible = true;
                return;
            }

            ShowStartupFailure("The Eir page could not load (" + args.WebErrorStatus + ").");
        }

        private void ShowStartupFailure(string detail)
        {
            backend.Dispose();
            startupMessage.Text = "Eir could not start.\r\n\r\n" + detail + "\r\n\r\nStartup log: " + backend.LogPath;
        }

        private bool IsAppPage(Uri uri)
        {
            return uri.Scheme == appUri.Scheme && uri.Host == appUri.Host && uri.Port == appUri.Port;
        }

        private void HandleNavigation(object sender, CoreWebView2NavigationStartingEventArgs args)
        {
            Uri uri;
            if (Uri.TryCreate(args.Uri, UriKind.Absolute, out uri) && IsAppPage(uri))
            {
                return;
            }

            args.Cancel = true;
            if (args.IsUserInitiated && !args.IsRedirected)
            {
                OpenWebLink(uri);
            }
        }

        private void HandleNewWindow(object sender, CoreWebView2NewWindowRequestedEventArgs args)
        {
            args.Handled = true;
            Uri uri;
            if (!args.IsUserInitiated || !Uri.TryCreate(args.Uri, UriKind.Absolute, out uri))
            {
                return;
            }

            if (IsAppPage(uri))
            {
                webView.CoreWebView2.Navigate(uri.AbsoluteUri);
                return;
            }

            OpenWebLink(uri);
        }

        private void OpenWebLink(Uri uri)
        {
            if (uri != null && (uri.Scheme == Uri.UriSchemeHttp || uri.Scheme == Uri.UriSchemeHttps))
            {
                OpenInShell(uri.AbsoluteUri);
            }
        }

        private void OpenExportsFolder(object sender, EventArgs args)
        {
            string outputFolder = Path.Combine(projectRoot, "output");
            try
            {
                Directory.CreateDirectory(outputFolder);
                OpenInShell(outputFolder);
            }
            catch (IOException error)
            {
                ShowOpenError(error.Message);
            }
            catch (UnauthorizedAccessException error)
            {
                ShowOpenError(error.Message);
            }
        }

        private void OpenInShell(string location)
        {
            try
            {
                using (Process.Start(new ProcessStartInfo(location) { UseShellExecute = true }))
                {
                }
            }
            catch (System.ComponentModel.Win32Exception error)
            {
                ShowOpenError(error.Message);
            }
        }

        private void ShowOpenError(string detail)
        {
            MessageBox.Show(this, detail, "Eir could not open the location", MessageBoxButtons.OK, MessageBoxIcon.Error);
        }

        protected override void OnFormClosing(FormClosingEventArgs args)
        {
            base.OnFormClosing(args);
            if (!args.Cancel)
            {
                closing = true;
                if (startupCancellation != null)
                {
                    startupCancellation.Cancel();
                }

                backend.Dispose();
            }
        }
    }
}
