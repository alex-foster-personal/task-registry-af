# Security

Please report vulnerabilities privately: open the repository's **Security** tab on GitHub and
choose **Report a vulnerability**. Do not open a public issue for a security problem.

The HTTP server has no authentication. It only binds to loopback, but any local user or process
that can connect to the port can read and write the registry. This is a documented limit.
